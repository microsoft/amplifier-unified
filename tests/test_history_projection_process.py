"""Real spawned-process boundary tests; all files are synthetic and test owned."""
import asyncio
import errno
import json
import os
from pathlib import Path
import sys
import threading
import time

import pytest

from amplifier_web.history_projection_process import ProcessProjector


class FakeModel:
    def __init__(self, home):
        self.home = Path(home)

    def project(self, inputs, *, check_budget):
        with (self.home / 'calls').open('a') as stream:
            stream.write(json.dumps({'pid': os.getpid(), 'value': inputs.get('value')}) + '\n')
        if inputs.get('die'):
            os._exit(23)
        if inputs.get('noisy'):
            print('unexpected output' * 400, flush=True)
        if inputs.get('memory'):
            from amplifier_web.history_projection_worker import MemoryLimit
            raise MemoryLimit()
        if inputs.get('allocate'):
            bytearray(1024 * 1024 * 1024)
        time.sleep(inputs.get('sleep', 0))
        check_budget()
        if inputs.get('retry'):
            return {'status': 'retry', 'reason': inputs['retry']}
        value = len(inputs.get('value', '')) if inputs.get('discardInput') else inputs.get('value')
        return {'status': 'complete', 'tree': {'value': value,
                'payload': 'x' * inputs.get('output', 0)},
                'paths': inputs.get('paths', []), 'revisions': inputs.get('revisions', []), 'diagnostics': {'pid': os.getpid()},
                'delta': inputs.get('delta')}


def projector(tmp_path, **kwargs):
    return ProcessProjector(tmp_path, _command=(sys.executable, str(Path(__file__).resolve()), 'worker'), **kwargs)


async def called(home, count=1):
    for _ in range(300):
        path = home / 'calls'
        if path.exists():
            lines = path.read_text().splitlines()
            if len(lines) >= count:
                return [json.loads(line) for line in lines]
        await asyncio.sleep(.01)
    raise AssertionError('Worker never reached requested phase')


async def test_lazy_spawn_result_reuse_digest_and_cleanup(tmp_path):
    owner = projector(tmp_path)
    assert owner._process is None and not list(tmp_path.iterdir())
    try:
        one, two = await asyncio.gather(
            owner.project({'value': 1, 'sleep': .15, 'delta': {'revision': 3}}, key='same'),
            owner.project({'delta': {'revision': 3}, 'sleep': .15, 'value': 1}, key='same'))
        assert one == two and one['delta'] == {'revision': 3}
        assert len(await called(tmp_path)) == 1
        three = await owner.project({'value': 2}, key='same')
        assert three['tree']['value'] == 2
        assert three['diagnostics']['pid'] == one['diagnostics']['pid'] != os.getpid()
        assert owner._input_bytes == 0
        assert not list(owner._root.rglob('*.input'))
        assert not list(owner._root.rglob('*.output'))
    finally:
        root = owner._root
        await owner.close()
    assert not root.exists()
    assert await owner.project({}, key='closed') == {'status': 'retry', 'reason': 'closed'}


async def test_cancelled_waiter_does_not_cancel_shared_projection(tmp_path):
    owner = projector(tmp_path)
    try:
        first = asyncio.create_task(owner.project({'value': 1, 'sleep': .3}, key='same'))
        await called(tmp_path)
        second = asyncio.create_task(owner.project({'sleep': .3, 'value': 1}, key='same'))
        await asyncio.sleep(.02)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await second)['tree']['value'] == 1
        assert len(await called(tmp_path)) == 1
    finally:
        await owner.close()


async def test_warm_read_does_not_schedule_each_artifact_cleanup_separately(tmp_path, monkeypatch):
    from amplifier_web import history_projection_process as transport
    owner = projector(tmp_path)
    try:
        await owner.project({'value': 'warm'}, key='warm')
        calls = []
        blocking = transport._blocking
        async def counted(call, *args, **kwargs):
            calls.append(call)
            return await blocking(call, *args, **kwargs)
        monkeypatch.setattr(transport, '_blocking', counted)
        result = await owner.project({'value': 'next'}, key='next')
        assert result['tree']['value'] == 'next'
        # Encode, move into the existing child, consume result plus cleanup.
        # Each extra handoff pays busy-host scheduling delay even for tiny I/O.
        assert len(calls) <= 3
        assert owner._input_bytes == 0
        assert not list(owner._root.rglob('*.input'))
        assert not list(owner._root.rglob('*.output'))
    finally:
        await owner.close()


async def test_close_settles_result_cleanup_before_releasing_spool(tmp_path, monkeypatch):
    from amplifier_web import history_projection_process as transport
    owner = projector(tmp_path, _inline_pipe_limit=0)
    entered, release = threading.Event(), threading.Event()
    remove = transport._remove_paths
    def held(paths):
        entered.set()
        assert release.wait(5)
        remove(paths)
    monkeypatch.setattr(transport, '_remove_paths', held)
    waiter = asyncio.create_task(owner.project({'value': 'held'}, key='held'))
    try:
        async with asyncio.timeout(5):
            while not entered.is_set():
                await asyncio.sleep(.001)
        closing = asyncio.create_task(owner.close())
        await asyncio.sleep(.02)
        assert not closing.done() and owner._input_bytes > 0
        release.set()
        await closing
        assert await waiter == {'status': 'retry', 'reason': 'closed'}
        assert owner._input_bytes == 0 and not owner._root.exists()
    finally:
        release.set()
        await owner.close()


async def test_spool_allocation_failure_recovers_on_next_request(tmp_path, monkeypatch):
    owner = projector(tmp_path)
    make_root = owner._make_root
    attempts = 0

    def fail_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(errno.ENOSPC, 'private storage path', str(tmp_path))
        return make_root()

    monkeypatch.setattr(owner, '_make_root', fail_once)
    try:
        failed = await owner.project({'value': 'private input'}, key='first')
        assert failed['status'] == 'retry' and failed['reason'] == 'worker_failed'
        assert owner._process is None and not list(tmp_path.iterdir())
        recovered = await owner.project({'value': 'recovered'}, key='second')
        assert recovered['status'] == 'complete' and recovered['tree']['value'] == 'recovered'
        assert attempts == 2 and len(await called(tmp_path)) == 1
        facts = failed['failure']
        assert (facts['stage'], facts['exceptionType'], facts['errno']) == ('spool_setup', 'OSError', errno.ENOSPC)
        assert 'private' not in json.dumps(failed) and str(tmp_path) not in json.dumps(failed)
        process, spool = owner._process, owner._root
    finally:
        await owner.close()
    assert process.returncode == 0 and not spool.exists()


@pytest.mark.parametrize('allocation_fails', [False, True])
async def test_cancelled_waiter_and_close_settle_pending_spool_allocation(tmp_path, monkeypatch, allocation_fails):
    owner = projector(tmp_path)
    entered, release = threading.Event(), threading.Event()
    make_root = owner._make_root
    roots = []

    def held_allocation():
        entered.set()
        assert release.wait(5)
        if allocation_fails:
            raise OSError(errno.ENOSPC, 'private allocation error')
        root = make_root()
        roots.append(root)
        return root

    monkeypatch.setattr(owner, '_make_root', held_allocation)
    waiter = asyncio.create_task(owner.project({'value': 'never sent'}, key='held'))
    try:
        async with asyncio.timeout(5):
            while not entered.is_set():
                await asyncio.sleep(.001)
        allocation = owner._root_task
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        closing = asyncio.create_task(owner.close())
        await asyncio.sleep(.01)
        assert not closing.done() and owner._root_task is allocation
        release.set()
        await asyncio.wait_for(closing, 5)
        await owner.close()  # completed close remains idempotent
        assert allocation.done() and not owner._tasks and owner._process is None
        assert not list(tmp_path.iterdir()) and all(not root.exists() for root in roots)
        assert await owner.project({}, key='closed') == {'status': 'retry', 'reason': 'closed'}
    finally:
        release.set()
        await owner.close()


async def test_bounded_queue_and_private_artifacts(tmp_path):
    owner = projector(tmp_path, _max_jobs=2)
    try:
        first = asyncio.create_task(owner.project({'sleep': .3}, key='one'))
        await called(tmp_path)
        second = asyncio.create_task(owner.project({'value': 2}, key='two'))
        await asyncio.sleep(.02)
        assert await owner.project({}, key='three') == {'status': 'retry', 'reason': 'queue_full'}
        if os.name == 'posix':
            assert owner._root.stat().st_mode & 0o777 == 0o700
            assert all(p.stat().st_mode & 0o777 == 0o600 for p in owner._root.rglob('*.input'))
        assert all(v['status'] == 'complete' for v in await asyncio.gather(first, second))
    finally:
        await owner.close()


@pytest.mark.parametrize(('options', 'inputs', 'reason'), [
    ({'_input_limit': 128}, {'value': 'x' * 129}, 'input_limit'),
    ({'_spool_limit': 256, '_output_limit': 128}, {'value': 'x' * 129}, 'spool_limit'),
    ({'_output_limit': 128}, {'output': 256}, 'output_limit'),
])
async def test_encoded_limits_leave_no_artifacts(tmp_path, options, inputs, reason):
    owner = projector(tmp_path, **options)
    try:
        assert await owner.project(inputs, key='limit') == {'status': 'retry', 'reason': reason}
        assert owner._input_bytes == 0
        assert not list(owner._root.rglob('*.input'))
        assert not list(owner._root.rglob('*.output'))
    finally:
        await owner.close()


async def test_aggregate_spool_limit_counts_active_and_waiting_inputs(tmp_path):
    owner = projector(tmp_path, _spool_limit=1200, _output_limit=256)
    try:
        active = asyncio.create_task(owner.project({'sleep': .3, 'padding': 'x' * 700}, key='active'))
        await called(tmp_path)
        charged = owner._input_bytes
        assert charged >= 700
        assert await owner.project({'padding': 'y' * 700}, key='other') == {
            'status': 'retry', 'reason': 'spool_limit'}
        assert owner._input_bytes == charged
        assert (await active)['status'] == 'complete'
        assert owner._input_bytes == 0
    finally:
        await owner.close()


@pytest.mark.parametrize(('inputs', 'reason'), [
    ({'die': True}, 'worker_stopped'), ({'sleep': 10}, 'timeout'),
    ({'memory': True}, 'memory_limit'), ({'allocate': True}, 'memory_limit'),
    ({'noisy': True}, 'worker_failed'),
])
async def test_failure_retires_and_next_request_respawns(tmp_path, inputs, reason):
    owner = projector(tmp_path, _timeout=1, _close_timeout=.15)
    try:
        result = await owner.project(inputs, key='failed')
        failure = result.pop('failure', None)
        if reason == 'memory_limit':
            assert failure['stage'] == 'model'
        assert result == {'status': 'retry', 'reason': reason}
        old_pid = (await called(tmp_path))[0]['pid']
        result = await owner.project({'value': 'recovered'}, key='next')
        assert result['status'] == 'complete'
        assert result['diagnostics']['pid'] != old_pid
    finally:
        await owner.close()


async def test_close_stops_blocked_worker_and_drains_queued_reads(tmp_path):
    owner = projector(tmp_path, _close_timeout=.15)
    active = asyncio.create_task(owner.project({'sleep': 20}, key='blocked'))
    await called(tmp_path)
    process = owner._process
    waiting = asyncio.create_task(owner.project({'value': 2}, key='queued'))
    before = time.monotonic()
    await owner.close()
    assert time.monotonic() - before < 2
    assert process.returncode is not None
    assert await active == {'status': 'retry', 'reason': 'closed'}
    assert await waiting == {'status': 'retry', 'reason': 'closed'}
    assert not owner._root.exists()
    await owner.close()


async def test_close_during_timeout_retirement_still_waits_for_owned_child(tmp_path):
    owner = projector(tmp_path, _timeout=.3, _close_timeout=.4)
    task = asyncio.create_task(owner.project({'sleep': 20}, key='blocked'))
    await called(tmp_path)
    process = owner._process
    for _ in range(100):
        if owner._process is None:
            break  # Timeout has detached the child and is waiting to retire it.
        await asyncio.sleep(.01)
    assert owner._process is None and process.returncode is None
    await owner.close()
    try:
        assert process.returncode is not None
        assert (await task)['reason'] == 'closed'
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


async def test_worker_stdin_eof_stops_even_uncooperative_model(tmp_path):
    owner = projector(tmp_path, _close_timeout=.15)
    task = asyncio.create_task(owner.project({'sleep': 20}, key='blocked'))
    await called(tmp_path)
    process = owner._process
    process.stdin.close()
    await asyncio.wait_for(process.wait(), 2)
    assert (await task)['reason'] == 'worker_stopped'
    await owner.close()


async def test_abrupt_host_death_reclaims_worker_and_queued_spool(tmp_path):
    host = await asyncio.create_subprocess_exec(sys.executable, str(Path(__file__).resolve()),
        'host-death', str(tmp_path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    receipt = json.loads(await asyncio.wait_for(host.stdout.readline(), 4))
    assert receipt['pending'] >= 1
    assert await asyncio.wait_for(host.wait(), 2) == 0
    root = Path(receipt['root'])
    for _ in range(300):
        if not root.exists():
            break
        await asyncio.sleep(.01)
    assert not root.exists()


async def test_encoding_and_decoding_are_off_loop_and_retries_are_bounded(tmp_path, monkeypatch):
    owner = projector(tmp_path, _inline_pipe_limit=0)
    encode, decode = owner._encode, owner._decode
    loop_thread = threading.get_ident()
    def slow_encode(*args):
        assert threading.get_ident() != loop_thread
        time.sleep(.12)
        return encode(*args)
    def slow_decode(*args):
        assert threading.get_ident() != loop_thread
        time.sleep(.12)
        return decode(*args)
    monkeypatch.setattr(owner, '_encode', slow_encode)
    monkeypatch.setattr(owner, '_decode', slow_decode)
    task = asyncio.create_task(owner.project({'value': 1}, key='one'))
    ticks = 0
    try:
        while not task.done():
            ticks += 1
            await asyncio.sleep(.01)
        assert (await task)['status'] == 'complete' and ticks >= 20
        assert await owner.project({'retry': 'not-a-public-reason'}, key='retry') == {
            'status': 'retry', 'reason': 'worker_failed'}
        assert await owner.project({'retry': 'source_changed'}, key='retry') == {
            'status': 'retry', 'reason': 'source_changed'}
    finally:
        await owner.close()



async def test_output_overflow_preserves_only_bounded_source_receipt_and_retires(tmp_path):
    owner = ProcessProjector(tmp_path, _command=(sys.executable, str(Path(__file__).resolve()), 'worker-small-output'))
    revisions = [['source', [[1, 2], 3, 4, 5]], ['missing', None]]
    try:
        result = await owner.project({'output': 2048, 'paths': ['source', 'missing'], 'revisions': revisions}, key='large')
        assert result == {'status': 'retry', 'reason': 'output_limit', 'revisions': revisions}
        assert owner._process is None
        assert not list(owner._root.rglob('*.output'))
        assert not list(owner._root.rglob('*.writing'))
        assert (await owner.project({'value': 'small'}, key='recovered'))['status'] == 'complete'
        assert len({row['pid'] for row in await called(tmp_path, 2)}) == 2
    finally:
        await owner.close()


@pytest.mark.parametrize('references', [
    {'paths': ['source'], 'revisions': [['different', None]]},
    {'paths': ['source'], 'revisions': [['source', 'not-a-stamp']]},
    {'paths': ['source'] * 2049, 'revisions': [['source', None]] * 2049},
    {'paths': ['x' * 4096] * 100, 'revisions': [['x' * 4096, None]] * 100},
])
async def test_output_overflow_rejects_invalid_or_oversized_receipt(tmp_path, references):
    owner = ProcessProjector(tmp_path, _command=(sys.executable, str(Path(__file__).resolve()), 'worker-small-output'))
    try:
        assert await owner.project({'output': 2048, **references}, key='large') == {'status': 'retry', 'reason': 'output_limit'}
        assert owner._process is None
        assert not list(owner._root.rglob('*.writing'))
    finally:
        await owner.close()


async def test_inline_pipe_small_and_multichunk_payloads_write_zero_spool_files(tmp_path, monkeypatch):
    from amplifier_web import history_projection_process as transport

    owner = projector(tmp_path)
    try:
        # Warm worker and confirm inlinePipe capability was negotiated.
        warm = await owner.project({'value': 'warm'}, key='warm')
        assert warm['status'] == 'complete' and warm['tree']['value'] == 'warm'
        assert owner._inline_pipe is True

        opened_spool_files = []
        file_decodes = []
        inline_decodes = []
        orig_open = transport.os.open
        orig_decode = owner._decode
        orig_decode_bytes = owner._decode_bytes

        def spy_open(path, flags, *args, **kwargs):
            text = str(path)
            if text.endswith(('.input', '.output')):
                opened_spool_files.append(text)
            return orig_open(path, flags, *args, **kwargs)

        def spy_decode(*args, **kwargs):
            file_decodes.append(True)
            return orig_decode(*args, **kwargs)

        def spy_decode_bytes(*args, **kwargs):
            inline_decodes.append(True)
            return orig_decode_bytes(*args, **kwargs)

        monkeypatch.setattr(transport.os, 'open', spy_open)
        monkeypatch.setattr(owner, '_decode', spy_decode)
        monkeypatch.setattr(owner, '_decode_bytes', spy_decode_bytes)

        # Small payload AND >64 KiB pipe-buffer multi-chunk payload (200 KiB in + 200 KiB out)
        # must both roundtrip entirely over pipes (0 host opens, 0 file decodes).
        small = await owner.project({'value': 'small-inline'}, key='small')
        assert small['status'] == 'complete' and small['tree']['value'] == 'small-inline'

        big_text = 'A' * (200 * 1024)
        large_inline = await owner.project({'value': big_text, 'output': 200 * 1024}, key='multi-chunk')
        assert large_inline['status'] == 'complete'
        assert large_inline['tree']['value'] == big_text
        assert len(large_inline['tree']['payload']) == 200 * 1024
        assert opened_spool_files == []
        assert file_decodes == []
        assert len(inline_decodes) == 2
        assert owner._input_bytes == 0
        assert not list(owner._root.rglob('*.input'))
        assert not list(owner._root.rglob('*.output'))
    finally:
        await owner.close()


async def test_inline_pipe_spills_cleanly_above_threshold_and_handles_mixed_directions(tmp_path, monkeypatch):
    owner = projector(tmp_path, _inline_pipe_limit=1024)
    file_decodes = []
    orig_decode = owner._decode

    def spy_decode(*args, **kwargs):
        file_decodes.append(True)
        return orig_decode(*args, **kwargs)

    monkeypatch.setattr(owner, '_decode', spy_decode)
    try:
        # 1. Both input and output exceed 1024 bytes -> spill both to private spool files.
        both = await owner.project({'value': 'I' * 4096, 'output': 4096}, key='both-spill')
        assert both['status'] == 'complete'
        assert both['tree']['value'] == 'I' * 4096 and len(both['tree']['payload']) == 4096
        assert len(file_decodes) == 1

        # 2. Small inline input + large spilled output -> file decode.
        out_only = await owner.project({'value': 'tiny', 'output': 4096}, key='out-spill')
        assert out_only['status'] == 'complete'
        assert out_only['tree']['value'] == 'tiny' and len(out_only['tree']['payload']) == 4096
        assert len(file_decodes) == 2

        # 3. Large spilled input + truly small inline output (discardInput avoids echoing 4096 B).
        in_only = await owner.project({'value': 'J' * 4096, 'discardInput': True, 'output': 16}, key='in-spill')
        assert in_only['status'] == 'complete'
        assert in_only['tree']['value'] == 4096 and len(in_only['tree']['payload']) == 16
        assert len(file_decodes) == 2, 'Small output from spilled input must arrive inline without file decode'

        assert owner._input_bytes == 0
        assert not list(owner._root.rglob('*.input'))
        assert not list(owner._root.rglob('*.output'))
    finally:
        await owner.close()


async def test_inline_pipe_legacy_worker_and_malformed_inline_response_recovery(tmp_path):
    # 1. Legacy custom worker advertising only {'type': 'ready'} without inlinePipe falls back to spool.
    legacy_script = tmp_path / 'legacy_worker.py'
    legacy_script.write_text(
        "import argparse, hashlib, json, sys\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--spool', required=True)\n"
        "p.add_argument('--cache-home', required=True)\n"
        "p.add_argument('--memory-limit', required=True)\n"
        "a = p.parse_args()\n"
        "spool = Path(a.spool)\n"
        "sys.stdout.write(json.dumps({'type': 'ready'}) + '\\n'); sys.stdout.flush()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if msg == {'stop': True}: break\n"
        "    assert 'inlineBytes' not in msg and 'inlineOutputLimit' not in msg\n"
        "    data = json.loads((spool / (msg['id'] + '.input')).read_bytes())\n"
        "    out = json.dumps({'status': 'complete', 'echo': data['value']}).encode()\n"
        "    (spool / (msg['id'] + '.output')).write_bytes(out)\n"
        "    sys.stdout.write(json.dumps({'type': 'result', 'id': msg['id'], 'bytes': len(out), 'digest': hashlib.sha256(out).hexdigest()}) + '\\n')\n"
        "    sys.stdout.flush()\n",
        encoding='utf-8',
    )
    owner = ProcessProjector(tmp_path, _command=(sys.executable, str(legacy_script)))
    try:
        res = await owner.project({'value': 'legacy-ok'}, key='legacy')
        assert res == {'status': 'complete', 'echo': 'legacy-ok'}
        assert owner._inline_pipe is False
    finally:
        await owner.close()

    # 2. Corrupt digest, truncated inline EOF, malformed inline:1, and oversized 400 KiB inline
    #    response against 1 KiB cap all retire promptly without hanging on paused stdout.
    for mode, expected_reason in (
        ('bad_digest', 'worker_failed'),
        ('truncated_eof', 'worker_stopped'),
        ('bad_inline_type', 'worker_failed'),
        ('oversized_400k', 'output_limit'),
    ):
        script = tmp_path / f'bad_{mode}.py'
        script.write_text(
            "import argparse, hashlib, json, sys\n"
            "p = argparse.ArgumentParser()\n"
            "p.add_argument('--spool', required=True)\n"
            "p.add_argument('--cache-home', required=True)\n"
            "p.add_argument('--memory-limit', required=True)\n"
            "p.parse_args()\n"
            "sys.stdout.write(json.dumps({'type': 'ready', 'inlinePipe': True}) + '\\n'); sys.stdout.flush()\n"
            "line = sys.stdin.buffer.readline()\n"
            "msg = json.loads(line)\n"
            "if 'inlineBytes' in msg:\n"
            "    sys.stdin.buffer.read(msg['inlineBytes'])\n"
            f"mode = {mode!r}\n"
            "if mode == 'bad_digest':\n"
            "    body = b'{\"status\":\"complete\"}'\n"
            "    hdr = {'type': 'result', 'id': msg['id'], 'bytes': len(body), 'digest': '0' * 64, 'inline': True}\n"
            "    sys.stdout.buffer.write(json.dumps(hdr).encode() + b'\\n' + body)\n"
            "elif mode == 'truncated_eof':\n"
            "    body = b'{\"status\":\"complete\"}'\n"
            "    hdr = {'type': 'result', 'id': msg['id'], 'bytes': len(body), 'digest': hashlib.sha256(body).hexdigest(), 'inline': True}\n"
            "    sys.stdout.buffer.write(json.dumps(hdr).encode() + b'\\n' + body[:5])\n"
            "elif mode == 'bad_inline_type':\n"
            "    body = b'{\"status\":\"complete\"}'\n"
            "    hdr = {'type': 'result', 'id': msg['id'], 'bytes': len(body), 'digest': hashlib.sha256(body).hexdigest(), 'inline': 1}\n"
            "    sys.stdout.buffer.write(json.dumps(hdr).encode() + b'\\n')\n"
            "elif mode == 'oversized_400k':\n"
            "    body = b'{\"status\":\"complete\",\"pad\":\"' + b'x' * 400000 + b'\"}'\n"
            "    hdr = {'type': 'result', 'id': msg['id'], 'bytes': len(body), 'digest': hashlib.sha256(body).hexdigest(), 'inline': True}\n"
            "    sys.stdout.buffer.write(json.dumps(hdr).encode() + b'\\n' + body)\n"
            "sys.stdout.buffer.flush()\n",
            encoding='utf-8',
        )
        bad_owner = ProcessProjector(
            tmp_path, _command=(sys.executable, str(script)),
            _inline_pipe_limit=1024, _close_timeout=0.3,
        )
        try:
            res = await asyncio.wait_for(bad_owner.project({'value': mode}, key=mode), timeout=5)
            assert res == {'status': 'retry', 'reason': expected_reason}, f'mode={mode}: {res}'
            assert bad_owner._process is None
            assert bad_owner._input_bytes == 0
        finally:
            await asyncio.wait_for(bad_owner.close(), timeout=5)


async def test_close_during_large_inline_response_drains_stdout_without_hanging(tmp_path):
    owner = projector(tmp_path, _close_timeout=0.3)
    try:
        warm = await owner.project({'value': 'warm'}, key='warm')
        assert warm['status'] == 'complete'
        task = asyncio.create_task(owner.project({'sleep': 0.05, 'output': 400 * 1024}, key='big-close'))
        await asyncio.sleep(0.08)
        await asyncio.wait_for(owner.close(), timeout=5)
        result = await asyncio.wait_for(task, timeout=5)
        assert result['status'] in {'complete', 'retry'}
        assert owner._input_bytes == 0
    finally:
        await asyncio.wait_for(owner.close(), timeout=5)


async def test_partial_inline_payload_eof_reclaims_parent_spool(tmp_path):
    root = tmp_path / 'projection-spool-partial'
    worker_dir = root / 'worker1'
    worker_dir.mkdir(parents=True)
    queued = root / 'queued.input'
    queued.write_bytes(b'{}')
    env = {**os.environ, 'AMPLIFIER_PROJECTION_INLINE_PIPE': '1'}
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(Path(__file__).resolve()), 'worker',
        '--spool', str(worker_dir), '--cache-home', str(tmp_path),
        '--memory-limit', str(768 * 1024 * 1024),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL, env=env,
    )
    ready = json.loads(await asyncio.wait_for(proc.stdout.readline(), 5))
    assert ready.get('inlinePipe') is True
    # Declare 100 inline bytes, send only 3 bytes, then close stdin to simulate abrupt host death.
    hdr = json.dumps({'id': 'a' * 32, 'digest': '0' * 64, 'inlineBytes': 100}).encode() + b'\n'
    proc.stdin.write(hdr + b'{}"')
    await proc.stdin.drain()
    proc.stdin.close()
    assert await asyncio.wait_for(proc.wait(), 5) == 0
    assert not root.exists(), 'EOF mid-inline-payload must classify as host abandonment and reclaim parent spool'


def test_encode_unlink_failure_still_releases_input_budget(tmp_path, monkeypatch):
    from pathlib import Path as _Path

    # Low inline cap forces an actual spool spill so PermissionError fires on unlink.
    owner = ProcessProjector(tmp_path, _input_limit=80000, _inline_pipe_limit=1024)
    orig_unlink = _Path.unlink
    unlink_called = []

    def fail_unlink(self, *args, **kwargs):
        if str(self).endswith('.input'):
            unlink_called.append(str(self))
            raise PermissionError('simulated unlink failure')
        return orig_unlink(self, *args, **kwargs)

    monkeypatch.setattr(_Path, 'unlink', fail_unlink)
    with pytest.raises(PermissionError, match='simulated unlink failure'):
        owner._encode_request(tmp_path / 'fail.input', {'a': 'x' * 70000, 'b': 'y' * 20000})
    assert unlink_called, 'Spill must actually attempt to unlink the created spool file'
    assert owner._input_bytes == 0

if __name__ == '__main__' and sys.argv[1:2] in (['worker'], ['worker-small-output']):
    import argparse
    from amplifier_web.history_projection_worker import run
    if sys.argv[1] == 'worker-small-output':
        import amplifier_web.history_projection_worker as worker
        worker.OUTPUT_LIMIT = 1024
    parser = argparse.ArgumentParser()
    parser.add_argument('--spool', required=True)
    parser.add_argument('--cache-home', required=True)
    parser.add_argument('--memory-limit', type=int, required=True)
    args = parser.parse_args(sys.argv[2:])
    run(args.spool, args.cache_home, model_factory=FakeModel, memory_limit=args.memory_limit)
elif __name__ == '__main__' and sys.argv[1:2] == ['host-death']:
    async def abrupt_exit():
        home = Path(sys.argv[2])
        owner = projector(home, _inline_pipe_limit=0)
        asyncio.create_task(owner.project({'sleep': 20}, key='active'))
        await called(home)
        asyncio.create_task(owner.project({'value': 'pending'}, key='queued'))
        while not list(owner._root.glob('*.input')):
            await asyncio.sleep(.01)
        print(json.dumps({'root': str(owner._root), 'pending': len(list(owner._root.glob('*.input')))}), flush=True)
        os._exit(0)
    asyncio.run(abrupt_exit())
