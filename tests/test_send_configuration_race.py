"""Regression tests for configuration-refresh, retention, and update-pending races during input admission."""
import asyncio
import json
import sys
import time

import pytest

from amplifier_web.errors import AppError
from amplifier_web.management import Management
from amplifier_web.runtime import RuntimeManager
from amplifier_web.service import AppService


BOOT_IDLE_WORKER = r'''
import json, os, sys, time

gate = sys.argv[1]
log_path = sys.argv[2]

def emit(value):
    print(json.dumps(value), flush=True)

for line in sys.stdin:
    data = json.loads(line)
    op = data['op']
    if op == 'start':
        with open(gate + '.started', 'w') as fh:
            fh.write(str(os.getpid()))
        while not os.path.exists(gate + '.release'):
            time.sleep(0.01)
        emit({'type': 'session.ready'})
        if os.path.exists(gate + '.idle_last'):
            emit({'type': 'runtime.ready'})
            emit({'type': 'session.idle'})
        else:
            emit({'type': 'session.idle'})
            emit({'type': 'runtime.ready'})
    elif op in {'send', 'retry'}:
        with open(log_path, 'a') as fh:
            fh.write(f"{op}:{data['input_id']}\n")
        gen_id = 'gen-' + data['input_id']
        if data.get('text') == 'ack-before-gen':
            emit({'op': 'reply', 'id': data['id'], 'result': {'accepted': True, 'inputId': data['input_id']}})
            time.sleep(0.08)
            emit({
                'type': 'generation.started',
                'generation_id': gen_id,
                'initial_input_id': data['input_id'],
                'input_ids': [data['input_id']],
                'interruptionRevision': data['interruptionRevision'],
                'observedAt': time.time(),
            })
            emit({'type': 'input.delivered', 'input_id': data['input_id']})
        elif data.get('text') == 'idle-before-ack':
            emit({
                'type': 'generation.started',
                'generation_id': gen_id,
                'initial_input_id': data['input_id'],
                'input_ids': [data['input_id']],
                'interruptionRevision': data['interruptionRevision'],
                'observedAt': time.time(),
            })
            emit({'type': 'input.delivered', 'input_id': data['input_id']})
            emit({
                'type': 'generation.finished',
                'generation_id': gen_id,
                'disposition': 'manager_turn_finished',
                'observedAt': time.time(),
            })
            emit({'type': 'session.idle'})
            time.sleep(0.05)
            emit({'op': 'reply', 'id': data['id'], 'result': {'accepted': True, 'inputId': data['input_id']}})
        else:
            emit({
                'type': 'generation.started',
                'generation_id': gen_id,
                'initial_input_id': data['input_id'],
                'input_ids': [data['input_id']],
                'interruptionRevision': data['interruptionRevision'],
                'observedAt': time.time(),
            })
            emit({'op': 'reply', 'id': data['id'], 'result': {'accepted': True, 'inputId': data['input_id']}})
            emit({'type': 'input.delivered', 'input_id': data['input_id']})
    elif op == 'control':
        with open(log_path, 'a') as fh:
            fh.write(f"control:{data['operation']}\n")
        args = data.get('arguments') or {}
        if data['operation'] == 'coordination.submit' and args.get('inputId') == 'peer-fast-1':
            pid_input = args['inputId']
            gen_id = 'gen-' + pid_input
            emit({
                'type': 'generation.started',
                'generation_id': gen_id,
                'initial_input_id': pid_input,
                'input_ids': [pid_input],
                'interruptionRevision': data['interruptionRevision'],
                'observedAt': time.time(),
            })
            emit({'type': 'input.delivered', 'input_id': pid_input})
            emit({
                'type': 'generation.finished',
                'generation_id': gen_id,
                'disposition': 'manager_turn_finished',
                'observedAt': time.time(),
            })
            emit({'type': 'session.idle'})
            time.sleep(0.05)
            emit({'op': 'reply', 'id': data['id'], 'result': {'accepted': True, 'inputId': pid_input}})
        else:
            emit({'op': 'reply', 'id': data['id'], 'result': {'accepted': True}})
    elif op == 'finish_turn':
        emit({
            'type': 'generation.finished',
            'generation_id': data['generation_id'],
            'disposition': 'manager_turn_finished',
            'observedAt': time.time(),
        })
        emit({'type': 'session.idle'})
    elif op == 'retire':
        emit({'op': 'reply', 'id': data['id'], 'result': {'retired': True}})
    elif op == 'stop':
        emit({'type': 'session.closed'})
        break
'''


async def _wait_for(predicate, *, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError('Condition not met before timeout')
        await asyncio.sleep(0.01)


async def _make_app(tmp_path, *, retention=None, release_immediately=False):
    worker = tmp_path / 'worker.py'
    worker.write_text(BOOT_IDLE_WORKER)
    gate = tmp_path / 'gate'
    log = tmp_path / 'inputs.log'
    if release_immediately:
        (tmp_path / 'gate.release').write_text('go')
    runtime = RuntimeManager(
        command=[sys.executable, str(worker), str(gate), str(log)],
        retention=retention or {'max_warm_workers': 4, 'idle_timeout_hours': 12},
    )
    app = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    app.management = Management(app)
    await app.dispatch('session.create', {})
    return app, runtime, log


async def test_send_survives_configuration_invalidation_during_cold_startup_and_boot_idle(tmp_path, monkeypatch):
    """Reproduces the Dec 18 race with a deterministic barrier forcing the boot-idle
    refresh_configuration task to run before _request('send') executes."""
    app, runtime, log = await _make_app(tmp_path)
    sid = app._session()['id']
    refresh_ran = asyncio.Event()
    original_refresh = app.refresh_configuration
    original_request = runtime._request

    async def observed_refresh(identity):
        pending_before = identity == sid and bool(app._session(sid).get('configurationPending'))
        try:
            return await original_refresh(identity)
        finally:
            if pending_before:
                refresh_ran.set()

    async def gated_request(target_sid, op, *args, **kwargs):
        if target_sid == sid and op == 'send':
            await asyncio.wait_for(refresh_ran.wait(), 5)
        return await original_request(target_sid, op, *args, **kwargs)

    monkeypatch.setattr(app, 'refresh_configuration', observed_refresh)
    monkeypatch.setattr(runtime, '_request', gated_request)

    send_task = None
    try:
        send_task = asyncio.create_task(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Confirm release'}, command_id='msg-1')
        )
        await _wait_for(lambda: (tmp_path / 'gate.started').exists())

        await app.management.invalidate_configuration(warm=False)
        assert app._session(sid)['configurationPending'] is True

        (tmp_path / 'gate.release').write_text('go')
        result = await asyncio.wait_for(send_task, 5)
        assert refresh_ran.is_set()
        assert result['accepted'] is True
        assert result['delivery'] == 'accepted'
        assert log.read_text().strip() == 'send:msg-1'
        assert sid in runtime.workers
        assert app._session(sid)['configurationPending'] is True
        assert not app._session(sid).get('configurationBusy')

        # Once the turn actually finishes and becomes idle, pending configuration retires the worker.
        await runtime._write(runtime.workers[sid], {'op': 'finish_turn', 'generation_id': 'gen-msg-1'})
        await _wait_for(lambda: sid not in runtime.workers and not app._session(sid).get('configurationPending'))
        assert not app._session(sid).get('configurationBusy')
    finally:
        (tmp_path / 'gate.release').write_text('go')
        await app.close()
        if send_task is not None and not send_task.done():
            send_task.cancel()
        if send_task is not None:
            await asyncio.gather(send_task, return_exceptions=True)


async def test_direct_invalidation_after_boot_idle_does_not_kill_inflight_send(tmp_path, monkeypatch):
    """Pins the claim-site gate directly: invalidate_configuration runs after boot
    session.idle sets status='idle' (with no subsequent event) while send is mid-admission."""
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_on_event = app.on_runtime_event
    invalidated = False

    async def invalidate_on_boot_idle(kind, payload):
        nonlocal invalidated
        await original_on_event(kind, payload)
        if not invalidated and kind == 'runtime.status' and payload.get('status') == 'idle' and payload.get('sessionId') == sid:
            invalidated = True
            await app.management.invalidate_configuration(warm=False)

    monkeypatch.setattr(app, 'on_runtime_event', invalidate_on_boot_idle)
    try:
        result = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Direct claim race'}, command_id='msg-direct'),
            5,
        )
        assert invalidated is True
        assert result['accepted'] is True
        assert result['delivery'] == 'accepted'
        assert log.read_text().strip() == 'send:msg-direct'
        assert sid in runtime.workers
        assert app._session(sid)['configurationPending'] is True
    finally:
        await app.close()


async def test_terminal_idle_before_send_ack_still_triggers_pending_configuration_refresh(tmp_path):
    """When a fast turn emits generation.finished + session.idle before the send reply returns,
    the post-reply idle check must still retire the stale-config worker once admission ends."""
    app, runtime, log = await _make_app(tmp_path)
    sid = app._session()['id']
    send_task = None
    try:
        send_task = asyncio.create_task(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'idle-before-ack'}, command_id='msg-fast')
        )
        await _wait_for(lambda: (tmp_path / 'gate.started').exists())
        await app.management.invalidate_configuration(warm=False)
        (tmp_path / 'gate.release').write_text('go')

        result = await asyncio.wait_for(send_task, 5)
        assert result['delivery'] == 'accepted'
        assert log.read_text().strip() == 'send:msg-fast'
        await _wait_for(lambda: sid not in runtime.workers and not app._session(sid).get('configurationPending'))
    finally:
        (tmp_path / 'gate.release').write_text('go')
        await app.close()
        if send_task is not None and not send_task.done():
            send_task.cancel()
        if send_task is not None:
            await asyncio.gather(send_task, return_exceptions=True)


async def test_idle_worker_with_unrelated_inflight_control_still_refreshes_on_invalidation(tmp_path):
    """Narrowing the refresh gate to has_input_admission must not block configuration
    retirement for an idle worker that merely has a non-input control in flight."""
    app, runtime, _ = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    try:
        await runtime.start(app._session(sid), app.on_runtime_event)
        await _wait_for(lambda: app._session(sid)['status'] in {'idle', 'ready'})
        app._session(sid)['status'] = 'idle'
        runtime.workers[sid]['inflight'].add('passive-read-1')
        assert not runtime.has_input_admission(sid)

        await app.management.invalidate_configuration(warm=False)
        await _wait_for(lambda: sid not in runtime.workers and not app._session(sid).get('configurationPending'))
    finally:
        await app.close()


async def test_update_pending_after_prepare_does_not_evict_worker_before_input_write(tmp_path, monkeypatch):
    """promote_generation() right after _start_for_input() must not retire the freshly prepared
    worker before send or collaboration_input admits; pre-existing idle update_pending workers
    still retire before a fresh send."""
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_start_for_input = runtime._start_for_input
    promoted = False
    prepared_pid = None

    async def promote_after_prepare(*args, **kwargs):
        nonlocal promoted, prepared_pid
        guard = await original_start_for_input(*args, **kwargs)
        if not promoted:
            promoted = True
            prepared_pid = runtime.workers[sid]['process'].pid
            runtime.promote_generation('next-generation')
            assert runtime.workers[sid]['update_pending'] is True
        return guard

    monkeypatch.setattr(runtime, '_start_for_input', promote_after_prepare)
    try:
        result = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Survive promote'}, command_id='msg-upd'),
            5,
        )
        assert promoted is True
        assert result['delivery'] == 'accepted'
        assert runtime.workers[sid]['process'].pid == prepared_pid
        assert log.read_text().strip() == 'send:msg-upd'

        # Finish turn so worker becomes idle with update_pending still set, then confirm
        # a new send retires the old-generation worker before running.
        await runtime._write(runtime.workers[sid], {'op': 'finish_turn', 'generation_id': 'gen-msg-upd'})
        await _wait_for(lambda: app._session(sid)['status'] == 'idle')
        result2 = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'New generation'}, command_id='msg-upd-2'),
            5,
        )
        assert result2['delivery'] == 'accepted'
        assert runtime.workers[sid]['process'].pid != prepared_pid
    finally:
        await app.close()


async def test_retention_sweep_retire_idle_and_retire_attachment_skip_worker_during_input_admission(tmp_path, monkeypatch):
    app, runtime, log = await _make_app(
        tmp_path, retention={'max_warm_workers': 0, 'idle_timeout_hours': 0}, release_immediately=True
    )
    sid = app._session()['id']
    original_request = runtime._request
    observed = []

    async def admit_after_retirement_attempts(target_sid, op, *args, **kwargs):
        if target_sid == sid and op == 'send':
            owner_id = runtime.workers[sid]['runtimeOwnerId']
            await runtime.retention.sweep()
            retired = await runtime.retire_idle(sid, owner_id, guard=lambda: False)
            attachment = await runtime.retire_attachment(sid, 'att-1', guard=lambda: False)
            observed.append((retired, attachment, sid in runtime.workers))
        return await original_request(target_sid, op, *args, **kwargs)

    monkeypatch.setattr(runtime, '_request', admit_after_retirement_attempts)
    try:
        # Nested _admitting_input cleans up cleanly even on exception.
        with pytest.raises(ValueError, match='boom'):
            with runtime._admitting_input(sid):
                with runtime._admitting_input(sid):
                    assert runtime.has_input_admission(sid) is True
                    raise ValueError('boom')
        assert runtime.has_input_admission(sid) is False

        result = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Do not evict'}, command_id='msg-ret'),
            5,
        )
        assert result['delivery'] == 'accepted'
        assert observed == [(False, 'busy', True)]
        assert log.read_text().strip() == 'send:msg-ret'
    finally:
        await app.close()


async def test_queued_turn_only_protected_and_pre_write_missing_worker_marks_first_send_failed(tmp_path, monkeypatch):
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_request = runtime._request
    killed_once = False

    async def drop_worker_before_admit(target_sid, op, *args, **kwargs):
        nonlocal killed_once
        if target_sid == sid and op == 'send' and not killed_once:
            killed_once = True
            await runtime.stop(sid, reason='configuration')
        return await original_request(target_sid, op, *args, **kwargs)

    monkeypatch.setattr(runtime, '_request', drop_worker_before_admit)
    try:
        with pytest.raises(AppError) as exc_info:
            await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'First send'}, command_id='msg-fail')
        assert exc_info.value.status == 503
        assert exc_info.value.code == 'worker_startup_failed'
        assert exc_info.value.receipt['delivery'] == 'failed'
        assert not log.exists()

        saved_msg = next(m for m in app._session(sid)['messages'] if m.get('inputId') == 'msg-fail')
        assert saved_msg['delivery']['status'] == 'failed'
        saved_receipt = json.loads(
            app.db.execute('SELECT receipt FROM commands WHERE id=?', ('msg-fail',)).fetchone()[0]
        )
        assert saved_receipt['accepted'] is False
        assert saved_receipt['delivery'] == 'failed'

        # Clean retry succeeds without requiring confirmUncertain.
        retried = await app.dispatch(
            'conversation.retry', {'sessionId': sid, 'inputId': 'msg-fail'}, include_state=False
        )
        assert retried['result']['delivery'] == 'accepted'
        assert log.read_text().strip() == 'retry:msg-fail'

        # queuedTurnOnly path also runs under _admitting_input and delivers cleanly.
        await runtime._write(runtime.workers[sid], {'op': 'finish_turn', 'generation_id': 'gen-msg-fail'})
        await _wait_for(lambda: app._session(sid)['status'] == 'idle')
        session = app._session(sid)
        app._message(session, 'user', 'Queued turn', 'chat', inputId='msg-queued',
                     queuedTurnOnly=True, delivery={'status': 'sending'})
        queued_result = await runtime.send(session, 'Queued turn', 'msg-queued', app.on_runtime_event)
        assert queued_result['accepted'] is True
        assert 'send:msg-queued' in log.read_text()
    finally:
        await app.close()


async def test_pre_write_missing_worker_on_uncertain_retry_preserves_unknown(tmp_path, monkeypatch):
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    session = app._session(sid)
    app._message(session, 'user', 'Earlier uncertain send', 'chat',
                 inputId='msg-uncertain', delivery={'status': 'unknown'})
    app.db.execute(
        'INSERT OR REPLACE INTO commands VALUES (?,?,?)',
        ('msg-uncertain', 'fp', json.dumps({
            'accepted': True, 'sessionId': sid, 'inputId': 'msg-uncertain', 'delivery': 'unknown',
        })),
    )
    app.db.commit()

    original_request = runtime._request

    async def drop_worker_before_retry_admit(target_sid, op, *args, **kwargs):
        if target_sid == sid and op == 'retry':
            await runtime.stop(sid, reason='configuration')
        return await original_request(target_sid, op, *args, **kwargs)

    monkeypatch.setattr(runtime, '_request', drop_worker_before_retry_admit)
    try:
        with pytest.raises(AppError) as exc_info:
            await app.dispatch(
                'conversation.retry',
                {'sessionId': sid, 'inputId': 'msg-uncertain', 'confirmUncertain': True},
                include_state=False,
            )
        assert exc_info.value.status == 503
        assert exc_info.value.code == 'worker_startup_failed'
        assert exc_info.value.receipt['delivery'] == 'unknown'
        saved_msg = next(m for m in app._session(sid)['messages'] if m.get('inputId') == 'msg-uncertain')
        assert saved_msg['delivery']['status'] == 'unknown'
        assert not log.exists()
    finally:
        await app.close()


async def test_partial_write_transport_error_still_retains_unknown_delivery(tmp_path, monkeypatch):
    """Only pre-_write() absence is classified as failed; a transport failure during _write()
    has an unknown outcome and must remain delivery='unknown'."""
    app, runtime, _ = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_write = runtime._write

    async def fail_send_write(row, data):
        if data.get('op') == 'send':
            raise BrokenPipeError('transport broke mid-write')
        return await original_write(row, data)

    monkeypatch.setattr(runtime, '_write', fail_send_write)
    try:
        with pytest.raises(BrokenPipeError):
            await app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Mid-write break'}, command_id='msg-pipe')
        saved_msg = next(m for m in app._session(sid)['messages'] if m.get('inputId') == 'msg-pipe')
        assert saved_msg['delivery']['status'] == 'unknown'
    finally:
        await app.close()


async def test_collaboration_input_survives_update_pending_and_handles_pre_write_missing_worker(tmp_path, monkeypatch):
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_start_for_input = runtime._start_for_input
    phase = 'promote'
    prepared_pid = None

    async def hooked_start(*args, **kwargs):
        nonlocal prepared_pid
        guard = await original_start_for_input(*args, **kwargs)
        prepared_pid = runtime.workers[sid]['process'].pid
        if phase == 'promote':
            runtime.promote_generation('next-generation')
        elif phase == 'stop':
            await runtime.stop(sid, reason='configuration')
        return guard

    monkeypatch.setattr(runtime, '_start_for_input', hooked_start)
    try:
        delivered = await runtime.collaboration_input(
            app._session(sid),
            {'inputId': 'peer-promote', 'text': 'Survive promote'},
            lambda: None,
            app.on_runtime_event,
        )
        assert delivered['accepted'] is True
        assert runtime.workers[sid]['process'].pid == prepared_pid
        assert 'control:coordination.submit' in log.read_text()

        phase = 'stop'
        not_sent = await runtime.collaboration_input(
            app._session(sid),
            {'inputId': 'peer-stop', 'text': 'Missing worker'},
            lambda: None,
            app.on_runtime_event,
        )
        assert not_sent['accepted'] is False
        assert not_sent['delivery'] == 'not_sent'
    finally:
        await app.close()


async def test_idle_last_boot_and_ack_before_generation_started_does_not_stop_worker(tmp_path):
    """Real workers ack before generation.started and can emit boot session.idle after
    runtime.ready. Even on a resumed chat with a prior terminal generation, the post-reply
    idle check must NOT stop a worker whose new turn has not finished yet."""
    (tmp_path / 'gate.idle_last').write_text('1')
    app, runtime, log = await _make_app(tmp_path)
    sid = app._session()['id']
    # Seed a prior completed generation (resumed chat shape) to pin input_id matching.
    app._session(sid)['collaborationGeneration'] = {
        'id': 'prior-gen', 'terminal': True, 'completed': True, 'inputIds': ['older-input'],
    }
    send_task = None
    try:
        send_task = asyncio.create_task(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'ack-before-gen'}, command_id='msg-idle-last')
        )
        await _wait_for(lambda: (tmp_path / 'gate.started').exists())
        await app.management.invalidate_configuration(warm=False)
        (tmp_path / 'gate.release').write_text('go')

        result = await asyncio.wait_for(send_task, 5)
        assert result['delivery'] == 'accepted'
        await _wait_for(lambda: app._session(sid)['status'] == 'working')
        assert sid in runtime.workers
        assert app._session(sid)['configurationPending'] is True
        assert log.read_text().strip() == 'send:msg-idle-last'

        await runtime._write(runtime.workers[sid], {'op': 'finish_turn', 'generation_id': 'gen-msg-idle-last'})
        await _wait_for(lambda: sid not in runtime.workers and not app._session(sid).get('configurationPending'))
    finally:
        (tmp_path / 'gate.release').write_text('go')
        await app.close()
        if send_task is not None and not send_task.done():
            send_task.cancel()
        if send_task is not None:
            await asyncio.gather(send_task, return_exceptions=True)


async def test_concurrent_control_after_promote_generation_does_not_evict_prepared_worker(tmp_path, monkeypatch):
    """After _start_for_input() prepares a worker, promoting generation and admitting a
    concurrent control must not retire the prepared worker before send writes."""
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_start_for_input = runtime._start_for_input
    prepared_pid = None
    control_result = None

    async def promote_and_control(*args, **kwargs):
        nonlocal prepared_pid, control_result
        guard = await original_start_for_input(*args, **kwargs)
        prepared_pid = runtime.workers[sid]['process'].pid
        runtime.promote_generation('next-generation')
        control_result = await runtime.control(sid, 'ping', {})
        return guard

    monkeypatch.setattr(runtime, '_start_for_input', promote_and_control)
    try:
        result = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'Survive control'}, command_id='msg-ctrl'),
            5,
        )
        assert control_result == {'accepted': True}
        assert result['delivery'] == 'accepted'
        assert runtime.workers[sid]['process'].pid == prepared_pid
        lines = log.read_text().splitlines()
        assert 'control:ping' in lines and 'send:msg-ctrl' in lines
    finally:
        await app.close()


async def test_concurrent_start_and_second_input_cannot_evict_prepared_worker_after_promote_generation(tmp_path, monkeypatch):
    """Once Input A prepares a worker and generation promotion sets update_pending, neither
    an external start() nor a concurrent Input B entering its pre-start path may retire A's
    prepared worker before A writes."""
    app, runtime, log = await _make_app(tmp_path, release_immediately=True)
    sid = app._session()['id']
    original_start_for_input = runtime._start_for_input
    prepared_pid = None
    second_result = None
    in_first = True

    async def promote_and_race_concurrent_callers(*args, **kwargs):
        nonlocal prepared_pid, second_result, in_first
        guard = await original_start_for_input(*args, **kwargs)
        if in_first:
            in_first = False
            prepared_pid = runtime.workers[sid]['process'].pid
            runtime.promote_generation('next-generation')
            # External start() (separate task, no input token) must not retire A's worker.
            await asyncio.create_task(runtime.start(app._session(sid), app.on_runtime_event))
            assert runtime.workers[sid]['process'].pid == prepared_pid
            # Concurrent Input B (its own token) entering pre-start fast path must not retire A's worker.
            second_result = await asyncio.create_task(
                runtime.send(app._session(sid), 'Second concurrent input', 'msg-b', app.on_runtime_event)
            )
            assert runtime.workers[sid]['process'].pid == prepared_pid
        return guard

    monkeypatch.setattr(runtime, '_start_for_input', promote_and_race_concurrent_callers)
    try:
        result_a = await asyncio.wait_for(
            app.dispatch('conversation.send', {'sessionId': sid, 'text': 'First input A'}, command_id='msg-a'),
            5,
        )
        assert result_a['delivery'] == 'accepted'
        assert second_result is not None and second_result.get('accepted') is True
        assert runtime.workers[sid]['process'].pid == prepared_pid
        lines = log.read_text().splitlines()
        assert 'send:msg-a' in lines and 'send:msg-b' in lines
    finally:
        await app.close()


async def test_peer_terminal_idle_before_ack_still_triggers_pending_configuration_refresh(tmp_path, monkeypatch):
    """When a peer collaboration_input finishes and emits session.idle before its reply returns,
    settlement in collaboration.drain must still trigger the deferred configuration refresh."""
    app, runtime, log = await _make_app(tmp_path)
    sid = app._session()['id']
    peer_id = 'peer-fast-1'
    monkeypatch.setattr(app.collaboration, 'guard', lambda _receipt: None)
    app.db.execute(
        'INSERT OR REPLACE INTO commands VALUES (?,?,?)',
        (
            peer_id,
            'peer-fp',
            json.dumps({
                'commandAction': 'coordination.send',
                'requestId': peer_id,
                'inputId': peer_id,
                'sender': {'sessionId': 'manager-1'},
                'target': {'sessionId': sid, 'workspace': str(tmp_path), 'executionRevision': 0},
                'delivery': 'queued',
                'text': 'peer-idle-before-ack',
                'createdAt': time.time(),
                'expiresAt': time.time() + 60,
            }),
        ),
    )
    app.db.commit()
    drain_task = None
    try:
        drain_task = asyncio.create_task(app.collaboration.drain(sid))
        await _wait_for(lambda: (tmp_path / 'gate.started').exists())
        await app.management.invalidate_configuration(warm=False)
        (tmp_path / 'gate.release').write_text('go')

        await asyncio.wait_for(drain_task, 5)
        assert 'control:coordination.submit' in log.read_text()
        await _wait_for(lambda: sid not in runtime.workers and not app._session(sid).get('configurationPending'))
    finally:
        (tmp_path / 'gate.release').write_text('go')
        await app.close()
        if drain_task is not None and not drain_task.done():
            drain_task.cancel()
        if drain_task is not None:
            await asyncio.gather(drain_task, return_exceptions=True)
