"""Focused acceptance tests for the warm helper worker and automatic lowest-effort resolution."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest

from amplifier_web import chat_helpers
from amplifier_web.helper_worker import (
    BUSY,
    HelperWorkerPool,
    MAX_FRAME_BYTES,
    binding_key,
    encode_frame,
    read_frame,
    read_frame_sync,
)
from amplifier_web.host import naming_provider
from amplifier_web.probe_diagnostics import HostProbeFailure, ProbeProcessFailure
from amplifier_web.prompt_suggestions import PromptSuggestions
from amplifier_web.provider_catalog import ProviderCatalog, model_key
from amplifier_web.provider_test import helper_completion, is_unsupported_effort_error
from amplifier_web.setup import SetupManager


def _write_fake_provider_pkg(root: Path, *, mode: str = 'normal') -> Path:
    """Create a real importable provider module package for subprocess worker tests."""
    pkg_root = root / 'fake_providers'
    mod_dir = pkg_root / 'amplifier_module_provider_fakehelper'
    mod_dir.mkdir(parents=True, exist_ok=True)
    code = f"""
import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace


class FakeHelperProvider:
    construct_count = 0

    def __init__(self, config=None, **kwargs):
        self.config = dict(config or {{}})
        self._is_schema = not self.config.get('api_key')
        if not self._is_schema:
            FakeHelperProvider.construct_count += 1
        self.instance_num = FakeHelperProvider.construct_count
        self.calls = 0

    def get_info(self):
        return {{
            'id': 'fakehelper',
            'display_name': 'Fake Helper',
            'defaults': {{'model': 'fake-fast'}},
            'config_fields': [],
            'capabilities': ['tools'],
        }}

    async def complete(self, request, **kwargs):
        self.calls += 1
        # Emit noisy stdout to prove binary protocol framing is protected.
        print('NOISY_SDK_STDOUT_LINE')
        mode = self.config.get('behavior', {mode!r})
        if mode == 'crash_after_dispatch':
            os._exit(2)
        if mode == 'slow_first' and self.calls == 1:
            await asyncio.sleep(0.35)
        if mode == 'slow_always':
            await asyncio.sleep(0.4)
        if mode == 'reject_effort_once' and request.reasoning_effort:
            err = RuntimeError('unsupported reasoning effort')
            err.status_code = 400
            raise err
        loop_id = id(asyncio.get_running_loop())
        payload = {{
            'pid': os.getpid(),
            'construct_count': FakeHelperProvider.construct_count,
            'instance_num': self.instance_num,
            'call_num': self.calls,
            'loop_id': loop_id,
            'cwd': os.getcwd(),
            'model': request.model,
            'effort': request.reasoning_effort,
            'prompt_len': len(request.messages[-1].content),
        }}
        return SimpleNamespace(
            content=[SimpleNamespace(type='text', text=json.dumps(payload))],
            model=request.model or 'fake-fast',
            usage={{'input_tokens': 10, 'output_tokens': 20, 'total_tokens': 30}},
        )

    async def close(self):
        marker = self.config.get('close_marker')
        if marker and not self._is_schema:
            Path(marker).write_text(f'closed:{{os.getpid()}}:{{self.instance_num}}', encoding='utf-8')
"""
    (mod_dir / '__init__.py').write_text(code, encoding='utf-8')
    return pkg_root


def _probe_cmd() -> list[str]:
    script = Path(__file__).resolve().parent.parent / 'amplifier_web' / 'provider_probe.py'
    return [sys.executable, '-B', '-s', str(script)]


def _worker_env(pkg_root: Path, home: Path) -> dict[str, str]:
    repo_root = Path(__file__).resolve().parent.parent
    existing = os.environ.get('PYTHONPATH', '')
    parts = [str(pkg_root), str(repo_root)]
    if existing:
        parts.append(existing)
    return {
        **os.environ,
        'PYTHONPATH': os.pathsep.join(parts),
        'AMPLIFIER_WEB_HOME': str(home),
    }


class _ByteStream:
    def __init__(self, data: bytes):
        self._buf = memoryview(data)
        self._pos = 0

    def read(self, n: int = -1) -> bytes:
        if self._pos >= len(self._buf):
            return b''
        if n < 0:
            n = len(self._buf) - self._pos
        chunk = bytes(self._buf[self._pos:self._pos + n])
        self._pos += len(chunk)
        return chunk


@pytest.mark.asyncio
async def test_binary_framing_handles_large_payloads_and_rejects_malformed():
    # Exceeds asyncio's default 64 KiB StreamReader.readline() limit by >2x.
    big_text = 'x' * 150_000
    raw = encode_frame({'id': 'big', 'text': big_text})
    assert read_frame_sync(_ByteStream(raw)) == {'id': 'big', 'text': big_text}
    assert read_frame_sync(_ByteStream(b'')) is None

    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    assert await read_frame(reader) == {'id': 'big', 'text': big_text}
    assert await read_frame(reader) is None

    with pytest.raises(ValueError, match='Truncated'):
        bad = asyncio.StreamReader()
        bad.feed_data(b'\x00\x00')
        bad.feed_eof()
        await read_frame(bad)

    with pytest.raises(ValueError, match='Invalid helper worker frame length'):
        oversized = asyncio.StreamReader()
        oversized.feed_data((MAX_FRAME_BYTES + 1).to_bytes(4, 'big'))
        oversized.feed_eof()
        await read_frame(oversized)

    with pytest.raises(ValueError, match='exceeded'):
        encode_frame({'blob': 'a' * (MAX_FRAME_BYTES + 10)})


@pytest.mark.asyncio
async def test_warm_worker_reuses_single_process_provider_and_loop(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    pkg_root = _write_fake_provider_pkg(tmp_path)
    close_marker = tmp_path / 'closed.txt'
    pool = HelperWorkerPool(home, idle_timeout=60.0)
    env = _worker_env(pkg_root, home)
    config = {'api_key': 'secret-1', 'close_marker': str(close_marker)}
    try:
        res1, rc1, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config=config,
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'hello 1', 'effort': 'minimal', 'effortAuto': True, 'timeout': 15},
            wait_limit=20,
        )
        assert rc1 == 0
        obs1 = json.loads(res1['helper']['text'])

        # Second compatible call (with large >100KB prompt) reuses same PID, provider, and event loop.
        res2, rc2, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config=config,
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'p' * 90_000, 'effort': 'minimal', 'effortAuto': True, 'timeout': 15},
            wait_limit=20,
        )
        assert rc2 == 0
        obs2 = json.loads(res2['helper']['text'])

        assert obs2['pid'] == obs1['pid']
        assert obs2['construct_count'] == 1
        assert obs2['instance_num'] == 1
        assert obs2['call_num'] == 2
        assert obs2['loop_id'] == obs1['loop_id']
        assert Path(obs1['cwd']).resolve() == home.resolve()
        assert obs1['effort'] == 'minimal'
        assert obs2['prompt_len'] == 90_000
    finally:
        await pool.close()

    assert close_marker.exists()
    assert f"closed:{obs1['pid']}:1" == close_marker.read_text(encoding='utf-8')


@pytest.mark.asyncio
async def test_warm_worker_busy_returns_immediately_and_cancel_keeps_worker_warm(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    pkg_root = _write_fake_provider_pkg(tmp_path, mode='slow_first')
    pool = HelperWorkerPool(home, idle_timeout=60.0)
    env = _worker_env(pkg_root, home)
    config = {'api_key': 'secret-1', 'behavior': 'slow_first'}
    try:
        # Start a slow first call.
        task1 = asyncio.create_task(pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config=config,
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'slow 1', 'timeout': 15},
            wait_limit=20,
        ))
        # Wait until worker is in use (after spawn/init, during slow complete).
        for _ in range(500):
            if pool._in_use and pool._worker is not None:
                break
            await asyncio.sleep(0.02)
        assert pool._in_use
        warm_slot = pool._worker

        # Concurrent call returns BUSY immediately without blocking.
        t0 = time.monotonic()
        concurrent = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config=config,
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'concurrent', 'timeout': 15},
            wait_limit=20,
        )
        assert concurrent is BUSY
        assert (time.monotonic() - t0) < 0.25

        # Cancel caller mid-flight; background drain discards the late reply and keeps worker warm.
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1

        # Wait for background drain to finish.
        for _ in range(500):
            if not pool._in_use:
                break
            await asyncio.sleep(0.02)
        assert not pool._in_use
        assert pool._worker is warm_slot

        # Next call reuses the exact same warm worker slot and provider instance!
        res2, rc2, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config=config,
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'after cancel', 'timeout': 15},
            wait_limit=20,
        )
        assert rc2 == 0
        obs2 = json.loads(res2['helper']['text'])
        assert pool._worker is warm_slot
        assert obs2['construct_count'] == 1
        assert obs2['call_num'] == 2
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_warm_worker_post_dispatch_crash_does_not_replay_and_recovers_next_call(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    pkg_root = _write_fake_provider_pkg(tmp_path, mode='crash_after_dispatch')
    pool = HelperWorkerPool(home, idle_timeout=60.0)
    env = _worker_env(pkg_root, home)
    try:
        with pytest.raises(ProbeProcessFailure):
            await pool.try_complete(
                command=_probe_cmd(),
                connection_id='fake',
                module='provider-fakehelper',
                config={'api_key': 'secret-1', 'behavior': 'crash_after_dispatch'},
                source=None,
                fallback_source=None,
                registry_home=str(home / 'foundation'),
                credential_generation='gen-1',
                env=env,
                request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'boom', 'timeout': 15},
                wait_limit=20,
            )
        assert pool._worker is None

        # Next call with healthy config starts a fresh worker and succeeds.
        res, rc, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config={'api_key': 'secret-1', 'behavior': 'normal'},
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-2',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'ok', 'timeout': 15},
            wait_limit=20,
        )
        assert rc == 0
        assert json.loads(res['helper']['text'])['call_num'] == 1
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_warm_worker_recycles_on_credential_rotation_idle_expiry_and_invalidate(tmp_path):
    home = tmp_path / 'home'
    home.mkdir()
    pkg_root = _write_fake_provider_pkg(tmp_path)
    marker1 = tmp_path / 'closed1.txt'
    marker2 = tmp_path / 'closed2.txt'
    pool = HelperWorkerPool(home, idle_timeout=0.25)
    env = _worker_env(pkg_root, home)
    try:
        res1, _, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config={'api_key': 'secret-1', 'close_marker': str(marker1)},
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'a', 'timeout': 15},
            wait_limit=20,
        )
        pid1 = json.loads(res1['helper']['text'])['pid']

        # Token/credential generation change spawns a new worker and gracefully closes old one.
        res2, _, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config={'api_key': 'secret-1', 'close_marker': str(marker2)},
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-2',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'b', 'timeout': 15},
            wait_limit=20,
        )
        pid2 = json.loads(res2['helper']['text'])['pid']
        assert pid2 != pid1

        # Wait for idle timeout to gracefully shut down worker #2.
        await asyncio.sleep(0.55)
        assert pool._worker is None
        assert marker1.exists()
        assert marker2.exists()
    finally:
        await pool.close()


def test_pool_invalidate_without_running_event_loop_does_not_raise(tmp_path):
    pool = HelperWorkerPool(tmp_path)
    pool.invalidate()  # Safe synchronously outside any event loop.


def test_default_helper_effort_resolution_and_connection_scoped_rejections(tmp_path):
    chat_helpers.clear_rejected_auto_efforts()
    catalog = ProviderCatalog(tmp_path / 'catalog.json')

    def put_catalog(key_str, module, models, request_efforts=None):
        info = {'version': 1, 'source': 'provider-api'}
        if request_efforts is not None:
            info['request_reasoning_efforts'] = request_efforts
        catalog.put(model_key(key_str), {
            'modelsSupported': True,
            'modelsProvenance': 'provider-api',
            'providerMetadata': {'module': module, 'modelListInfo': info},
            'models': models,
        })

    # 1. Declared efforts: picks lowest of ('none', 'minimal', 'low').
    put_catalog('k-openai', 'provider-openai', [{'id': 'gpt-6-luna', 'capabilities': ['fast', 'reasoning']}],
                {'gpt-6-luna': ['none', 'low', 'medium', 'high']})
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-openai', 'provider-openai', 'gpt-6-luna', binding_key='b-openai') == ('none', True)

    put_catalog('k-anth', 'provider-anthropic', [{'id': 'claude-haiku-5-5', 'capabilities': ['fast', 'thinking']}],
                {'claude-haiku-5-5': ['low', 'medium', 'high'], 'claude-haiku-4-5': [], 'pro-only': ['medium', 'high']})
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-anth', 'provider-anthropic', 'claude-haiku-5-5', binding_key='b-anth') == ('low', True)
    # Explicit [] and medium-only models get None.
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-anth', 'provider-anthropic', 'claude-haiku-4-5', binding_key='b-anth') == (None, False)
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-anth', 'provider-anthropic', 'pro-only', binding_key='b-anth') == (None, False)

    # 2. Undeclared efforts: thinking/reasoning capability -> 'minimal'; non-thinking -> None.
    put_catalog('k-gem', 'provider-gemini', [
        {'id': 'gemini-3.5-flash-lite', 'capabilities': ['fast', 'thinking']},
        {'id': 'plain-model', 'capabilities': ['fast']},
    ])
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-gem', 'provider-gemini', 'gemini-3.5-flash-lite', binding_key='b-gem-a') == ('minimal', True)
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-gem', 'provider-gemini', 'plain-model', binding_key='b-gem-a') == (None, False)

    # 3. Rejection cache is scoped to connection binding, not bare module+model.
    chat_helpers.record_rejected_auto_effort('b-gem-a', 'gemini-3.5-flash-lite', 'minimal')
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-gem', 'provider-gemini', 'gemini-3.5-flash-lite', binding_key='b-gem-a') == (None, False)
    assert chat_helpers.resolve_default_helper_effort(catalog, 'k-gem', 'provider-gemini', 'gemini-3.5-flash-lite', binding_key='b-gem-b') == ('minimal', True)
    chat_helpers.clear_rejected_auto_efforts()


@pytest.mark.asyncio
async def test_helper_completion_auto_effort_fallback_and_non_retry_cases():
    class ConfigurationError(Exception):
        pass

    class AuthenticationError(Exception):
        status_code = 400

    class RejectEffortProvider:
        def __init__(self, mode):
            self.mode = mode
            self.seen_efforts = []

        async def complete(self, request, **kwargs):
            self.seen_efforts.append(request.reasoning_effort)
            if self.mode == 'reject_effort' and request.reasoning_effort is not None:
                raise ConfigurationError('effort not supported')
            if self.mode == 'always_400':
                err = RuntimeError('bad prompt')
                err.status_code = 400
                raise err
            if self.mode == 'auth_400':
                raise AuthenticationError('bad key')
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='{"suggestion":"hi"}')], model='m1', usage=None)

    # Auto effort retries once on ConfigurationError and flags effortFallback=True.
    p1 = RejectEffortProvider('reject_effort')
    out1 = await helper_completion(p1, {}, 'm1', 'hello', effort='minimal', effort_auto=True, timeout=10)
    assert out1['text'] == '{"suggestion":"hi"}'
    assert out1.get('effortFallback') is True
    assert p1.seen_efforts == ['minimal', None]

    # Explicit user effort NEVER retries.
    p2 = RejectEffortProvider('reject_effort')
    out2 = await helper_completion(p2, {}, 'm1', 'hello', effort='minimal', effort_auto=False, timeout=10)
    assert 'error' in out2
    assert p2.seen_efforts == ['minimal']

    # Unrelated 400 that also fails without effort does NOT set effortFallback.
    p3 = RejectEffortProvider('always_400')
    out3 = await helper_completion(p3, {}, 'm1', 'hello', effort='minimal', effort_auto=True, timeout=10)
    assert 'error' in out3
    assert not out3.get('effortFallback')

    # Auth errors never retry even if status_code == 400.
    p4 = RejectEffortProvider('auth_400')
    out4 = await helper_completion(p4, {}, 'm1', 'hello', effort='minimal', effort_auto=True, timeout=10)
    assert 'error' in out4
    assert p4.seen_efforts == ['minimal']
    assert not is_unsupported_effort_error(AuthenticationError('x'))


@pytest.mark.asyncio
async def test_mounted_naming_retries_auto_effort_and_preserves_string_return():
    chat_helpers.clear_rejected_auto_efforts()

    class InvalidRequestError(Exception):
        pass

    seen = []

    class FakeStamped:
        async def complete(self, request, **kwargs):
            seen.append(request.reasoning_effort)
            if request.reasoning_effort is not None:
                raise InvalidRequestError('minimal unsupported')
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='Compact Title')])

    class FakeProvider:
        config = {}

        def get_info(self):
            return SimpleNamespace(defaults={})

    hook = SimpleNamespace(_stamped_provider=lambda prov: FakeStamped())
    title = await naming_provider._call_mounted(
        hook, FakeProvider(), 'Name this chat',
        model='gem-x', effort='minimal', effort_auto=True, binding_key='bind-naming-1',
    )
    assert title == 'Compact Title'
    assert isinstance(title, str)
    assert seen == ['minimal', None]
    assert chat_helpers.is_rejected_auto_effort('bind-naming-1', 'gem-x', 'minimal') is True
    chat_helpers.clear_rejected_auto_efforts()


def test_ephemeral_setup_manager_has_no_helper_pool_while_prompt_suggestions_owns_one(tmp_path):
    ephemeral = SetupManager(tmp_path, global_only=True, allow_missing_workspace=True)
    assert ephemeral.helper_pool is None

    import sqlite3
    db = sqlite3.connect(':memory:')
    fake_service = SimpleNamespace(db=db, data_dir=tmp_path, state={}, management=None, closed=False)
    ps = PromptSuggestions(fake_service)
    assert isinstance(ps.helper_pool, HelperWorkerPool)
    assert ps.manager.helper_pool is ps.helper_pool
    db.close()


@pytest.mark.asyncio
async def test_warm_worker_startup_auth_error_and_setup_manager_busy_fallback(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    home.mkdir()
    # Startup AuthenticationError surfaces sanitized error with authenticationRequired=True.
    pkg_root = tmp_path / 'auth_providers'
    mod_dir = pkg_root / 'amplifier_module_provider_authfail'
    mod_dir.mkdir(parents=True, exist_ok=True)
    (mod_dir / '__init__.py').write_text(
        "class AuthenticationError(Exception): pass\n"
        "class AuthFailProvider:\n"
        "    def __init__(self, config=None, **kwargs):\n"
        "        if (config or {}).get('api_key'): raise AuthenticationError('bad key')\n"
        "    def get_info(self): return {'id': 'authfail', 'defaults': {}, 'config_fields': []}\n",
        encoding='utf-8',
    )
    pool = HelperWorkerPool(home, idle_timeout=60.0)
    env = _worker_env(pkg_root, home)
    try:
        err_dict, rc, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='authfail',
            module='provider-authfail',
            config={'api_key': 'bad'},
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-auth',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'm', 'prompt': 'hi', 'timeout': 10},
            wait_limit=15,
        )
        assert rc == 0
        assert err_dict.get('error')
        assert err_dict.get('authenticationRequired') is True
        assert pool._worker is None
    finally:
        await pool.close()

    # SetupManager.probe falls back to one-shot when pool returns BUSY, and passes effortAuto through.
    good_pkg = _write_fake_provider_pkg(tmp_path, mode='reject_effort_once')
    good_env = _worker_env(good_pkg, home)
    mgr_pool = HelperWorkerPool(home, idle_timeout=60.0)
    mgr = SetupManager(home, global_only=True, allow_missing_workspace=True, helper_pool=mgr_pool)
    monkeypatch.setattr(
        mgr, 'probe_snapshot',
        lambda action, args, ws: {
            'module': 'provider-fakehelper',
            'raw': {'api_key': 'k1'},
            'config': {'api_key': 'k1', 'behavior': 'reject_effort_once'},
            'env': good_env,
            'credentialGeneration': 'gen-k1',
            'source': None,
            'registryHome': str(home / 'foundation'),
        },
    )
    monkeypatch.setattr('amplifier_web.runtime.probe_command', lambda script: _probe_cmd())
    try:
        # Warm worker path propagates effortAuto and returns effortFallback=True.
        out = await mgr.probe(
            'helper.complete',
            {'id': 'fake', 'model': 'fake-fast', 'effort': 'minimal', 'effortAuto': True, 'prompt': 'hi', 'timeout': 15},
            str(home),
        )
        assert out.get('effortFallback') is True
        assert json.loads(out['text'])['effort'] is None

        # Simulate busy warm worker -> SetupManager.probe falls back to one-shot seamlessly.
        mgr_pool._in_use = True
        out_busy = await mgr.probe(
            'helper.complete',
            {'id': 'fake', 'model': 'fake-fast', 'effort': 'minimal', 'effortAuto': True, 'prompt': 'hi2', 'timeout': 15},
            str(home),
        )
        mgr_pool._in_use = False
        assert out_busy.get('effortFallback') is True
        assert json.loads(out_busy['text'])['pid'] != json.loads(out['text'])['pid']
    finally:
        await mgr.close()


@pytest.mark.asyncio
async def test_failed_drain_after_accepting_frame_never_replays_request(tmp_path, monkeypatch):
    """A ConnectionResetError raised during stdin.drain() after bytes were written must NOT replay."""
    from amplifier_web import helper_worker as hw

    dispatched_frames = []

    class FakeStdin:
        def __init__(self, *, fail_drain_on_call: int):
            self._buf = bytearray()
            self._fail_drain_on_call = fail_drain_on_call
            self._writes = 0
            self.closed = False

        def write(self, data: bytes):
            self._buf.extend(data)

        async def drain(self):
            self._writes += 1
            if self._writes == self._fail_drain_on_call:
                dispatched_frames.append(bytes(self._buf))
                raise ConnectionResetError('reset during drain after write')

        def close(self):
            self.closed = True

    class FakeProcess:
        def __init__(self):
            self.stdin = FakeStdin(fail_drain_on_call=1)
            self.stdout = asyncio.StreamReader()
            self.stderr = asyncio.StreamReader()
            self.stderr.feed_eof()
            self.returncode = None

    proc = FakeProcess()
    pool = HelperWorkerPool(tmp_path, idle_timeout=60.0)
    env = {'AMPLIFIER_WEB_HOME': str(tmp_path)}
    key = binding_key(
        command=['fake-py'],
        connection_id='c1',
        module='provider-fake',
        source=None,
        fallback_source=None,
        registry_home=str(tmp_path),
        cwd=tmp_path,
        config={},
        credential_generation='g1',
        env=env,
    )
    stderr_task = asyncio.create_task(asyncio.sleep(0, result=''))
    pool._worker = hw._WorkerSlot(binding_key=key, process=proc, stderr_task=stderr_task, created_at=time.monotonic())

    spawn_calls = 0

    async def fake_spawn(*args, **kwargs):
        nonlocal spawn_calls
        spawn_calls += 1
        raise AssertionError('Must not spawn a second worker to replay an ambiguous drain failure')

    async def fake_stop(process, *readers, grace=0):
        process.returncode = 1
        for reader in readers:
            if not reader.done():
                reader.cancel()

    monkeypatch.setattr(hw, 'spawn', fake_spawn)
    monkeypatch.setattr(hw, 'stop', fake_stop)
    try:
        with pytest.raises(ProbeProcessFailure):
            await pool.try_complete(
                command=['fake-py'],
                connection_id='c1',
                module='provider-fake',
                config={},
                source=None,
                fallback_source=None,
                registry_home=str(tmp_path),
                credential_generation='g1',
                env=env,
                request_payload={'action': 'helper.complete', 'model': 'm', 'prompt': 'do-not-replay', 'timeout': 10},
                wait_limit=10,
            )
        assert len(dispatched_frames) == 1
        assert spawn_calls == 0
        assert pool._worker is None
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_cancel_between_frame_header_and_body_preserves_warm_worker_sync(tmp_path, monkeypatch):
    """Cancelling after the 4-byte length header arrives keeps frame sync via the shielded reader task."""
    from amplifier_web import helper_worker as hw

    sent_ids = []

    class RecordingStdin:
        def __init__(self, stdout: asyncio.StreamReader):
            self._buf = bytearray()
            self._stdout = stdout
            self._call = 0

        def write(self, data: bytes):
            self._buf.extend(data)

        async def drain(self):
            # Decode complete framed requests as soon as they are written.
            while len(self._buf) >= 4:
                size = int.from_bytes(self._buf[:4], 'big')
                if len(self._buf) < 4 + size:
                    break
                payload = json.loads(bytes(self._buf[4:4 + size]).decode('utf-8'))
                del self._buf[:4 + size]
                if payload.get('action') == 'helper.complete':
                    sent_ids.append(payload['id'])
                    self._call += 1
                    frame = encode_frame({'id': payload['id'], 'helper': {'text': f'reply-{self._call}', 'model': 'm'}})
                    if self._call == 1:
                        # Deliver ONLY the 4-byte length header first; body arrives after cancellation!
                        self._stdout.feed_data(frame[:4])
                        self._pending_body = frame[4:]
                    else:
                        self._stdout.feed_data(frame)

        def close(self):
            pass

    stdout = asyncio.StreamReader()
    stdin = RecordingStdin(stdout)
    stderr = asyncio.StreamReader()
    stderr.feed_eof()
    proc = SimpleNamespace(stdin=stdin, stdout=stdout, stderr=stderr, returncode=None)

    pool = HelperWorkerPool(tmp_path, idle_timeout=60.0)
    env = {'AMPLIFIER_WEB_HOME': str(tmp_path)}
    key = binding_key(
        command=['fake-py'],
        connection_id='c1',
        module='provider-fake',
        source=None,
        fallback_source=None,
        registry_home=str(tmp_path),
        cwd=tmp_path,
        config={},
        credential_generation='g1',
        env=env,
    )
    stderr_task = asyncio.create_task(asyncio.sleep(0, result=''))
    slot = hw._WorkerSlot(binding_key=key, process=proc, stderr_task=stderr_task, created_at=time.monotonic())
    pool._worker = slot

    async def fake_stop(process, *readers, grace=0):
        process.returncode = 0
        for reader in readers:
            if not reader.done():
                reader.cancel()

    monkeypatch.setattr(hw, 'stop', fake_stop)
    try:
        task1 = asyncio.create_task(pool.try_complete(
            command=['fake-py'],
            connection_id='c1',
            module='provider-fake',
            config={},
            source=None,
            fallback_source=None,
            registry_home=str(tmp_path),
            credential_generation='g1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'm', 'prompt': 'p1', 'timeout': 10},
            wait_limit=10,
        ))
        # Wait until header bytes are buffered and read_frame has consumed the 4-byte header.
        for _ in range(100):
            if sent_ids:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.02)
        assert len(sent_ids) == 1

        # Cancel right between header and body!
        task1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task1

        # Now deliver the body for request #1; background drain must finish cleanly and keep slot alive!
        stdout.feed_data(stdin._pending_body)
        for _ in range(100):
            if not pool._in_use:
                break
            await asyncio.sleep(0.01)
        assert not pool._in_use
        assert pool._worker is slot

        # Next request reads reply-2 cleanly on the exact same slot (no framing desync).
        res2, rc2, _ = await pool.try_complete(
            command=['fake-py'],
            connection_id='c1',
            module='provider-fake',
            config={},
            source=None,
            fallback_source=None,
            registry_home=str(tmp_path),
            credential_generation='g1',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'm', 'prompt': 'p2', 'timeout': 10},
            wait_limit=10,
        )
        assert rc2 == 0
        assert res2['helper']['text'] == 'reply-2'
        assert pool._worker is slot
    finally:
        await pool.close()


def test_describe_revision_stable_after_auto_effort_rejection_and_configure_succeeds(tmp_path):
    """Recording an automatic effort rejection must NOT invalidate the Settings optimistic revision."""
    chat_helpers.clear_rejected_auto_efforts()
    home = tmp_path / 'home'
    home.mkdir()
    catalog = ProviderCatalog(home / 'catalog.json')
    mgr = SetupManager(home, global_only=True, allow_missing_workspace=True, catalog=catalog)
    mgr.store.update(str(home), 'global', lambda data: {
        **data,
        'config': {
            'providers': [
                {'module': 'provider-gemini', 'id': 'gemini', 'config': {'api_key': 'k-test', 'default_model': 'gemini-3.5-flash-lite'}},
            ]
        },
    })
    shared_key = mgr.catalog_key({'id': 'gemini'}, str(home))
    catalog.put(model_key(shared_key), {
        'modelsSupported': True,
        'modelsProvenance': 'provider-api',
        'providerMetadata': {'module': 'provider-gemini', 'modelListInfo': {'version': 1, 'source': 'provider-api'}},
        'models': [{'id': 'gemini-3.5-flash-lite', 'capabilities': ['fast', 'thinking']}],
    })
    before = chat_helpers.describe(mgr, str(home))
    assert before['resolved']['effort'] == 'minimal'
    assert before['resolved']['effortAuto'] is True

    resolved = chat_helpers.resolve_helper_model(mgr, str(home))
    chat_helpers.record_rejected_auto_effort(resolved['bindingKey'], 'gemini-3.5-flash-lite', 'minimal')

    after = chat_helpers.describe(mgr, str(home))
    assert after['resolved']['effort'] is None
    assert after['resolved']['effortAuto'] is False
    assert after['revision'] == before['revision']

    # Saving Settings with the client's previously observed revision succeeds without 409 conflict.
    updated = chat_helpers.configure(
        mgr,
        {'suggestedMessages': False, 'expectedRevision': before['revision']},
        str(home),
    )
    assert updated['chatHelpers']['suggestedMessages'] is False
    chat_helpers.clear_rejected_auto_efforts()


@pytest.mark.asyncio
async def test_mounted_naming_enforces_deadline_and_ignores_blank_fallback():
    chat_helpers.clear_rejected_auto_efforts()

    class InvalidRequestError(Exception):
        pass

    class BlankFallbackStamped:
        async def complete(self, request, **kwargs):
            if request.reasoning_effort is not None:
                raise InvalidRequestError('minimal unsupported')
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='   \n\t  ')])

    class SlowStamped:
        async def complete(self, request, **kwargs):
            await asyncio.sleep(0.5)
            return SimpleNamespace(content=[SimpleNamespace(type='text', text='Late')])

    class FakeProvider:
        config = {}

        def get_info(self):
            return SimpleNamespace(defaults={})

    # Whitespace-only fallback output must NOT mark the effort as rejected.
    hook_blank = SimpleNamespace(_stamped_provider=lambda prov: BlankFallbackStamped())
    await naming_provider._call_mounted(
        hook_blank, FakeProvider(), 'Name this chat',
        model='gem-blank', effort='minimal', effort_auto=True, binding_key='bind-blank',
    )
    assert chat_helpers.is_rejected_auto_effort('bind-blank', 'gem-blank', 'minimal') is False

    # Timeout deadline is enforced on mounted completion calls.
    hook_slow = SimpleNamespace(_stamped_provider=lambda prov: SlowStamped())
    with pytest.raises(TimeoutError):
        await naming_provider._call_mounted(
            hook_slow, FakeProvider(), 'Name this chat',
            model='gem-slow', effort='minimal', effort_auto=True, binding_key='bind-slow', timeout=0.05,
        )
    chat_helpers.clear_rejected_auto_efforts()


def test_invalidate_without_loop_preserves_live_worker_for_close(tmp_path):
    """Calling invalidate() synchronously with no running loop must not orphan a live slot."""
    home = tmp_path / 'home'
    home.mkdir()
    pkg_root = _write_fake_provider_pkg(tmp_path)
    marker = tmp_path / 'closed_noloop.txt'
    pool = HelperWorkerPool(home, idle_timeout=60.0)
    env = _worker_env(pkg_root, home)

    async def start_worker():
        res, rc, _ = await pool.try_complete(
            command=_probe_cmd(),
            connection_id='fake',
            module='provider-fakehelper',
            config={'api_key': 'secret-1', 'close_marker': str(marker)},
            source=None,
            fallback_source=None,
            registry_home=str(home / 'foundation'),
            credential_generation='gen-noloop',
            env=env,
            request_payload={'action': 'helper.complete', 'model': 'fake-fast', 'prompt': 'hi', 'timeout': 15},
            wait_limit=20,
        )
        assert rc == 0
        assert res['helper']['text']

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(start_worker())
        assert pool._worker is not None
        # Now call invalidate() with NO running event loop!
        pool.invalidate()
        assert pool._worker is not None
        assert pool._worker.retire_after_use is True
        # Closing the pool retires the live worker cleanly instead of orphaning it.
        loop.run_until_complete(pool.close())
        assert pool._worker is None
        assert marker.exists()
    finally:
        loop.close()

