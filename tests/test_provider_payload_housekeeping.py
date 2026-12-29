"""Tests for externalized provider payload reads, redaction, 12h expiry, and CI-coordinated pruning."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_core import HookRegistry, HookResult
from amplifier_foundation.session.shared_state import SharedSessionStore
from filelock import FileLock
from test_provider_payloads import capture, index
from test_update_retention import manager_fixture

from amplifier_web import (
    event_log_view,
    event_window,
    provider_payloads,
    storage_cleanup,
)
from amplifier_web.provider_payload_housekeeping import (
    DEFAULT_KEEP_HOURS,
    prune_provider_payloads,
    strip_aged_inline_provider_payloads,
)
from amplifier_web.provider_payloads import (
    DIRECTORY,
    LOCK_NAME,
    TEMP_PREFIX,
    TEMP_SUFFIX,
    open_record,
    save,
)
from amplifier_web.provider_recording import install_request_redaction


def _write_session_ci(projects_root: Path, slug: str, sid: str) -> Path:
    ci = projects_root / slug / 'sessions' / sid / 'context-intelligence'
    ci.mkdir(parents=True, exist_ok=True)
    return ci


def _create_inactive_root_fixture(
    projects_root: Path, state_root: Path, workspace: Path, sid: str, *, age_days: int = 3,
) -> Path:
    """Create a real CI 1.0.0 capture + matching Foundation SharedSessionStore execution lock."""
    canonical = str(workspace.resolve())
    slug = canonical.replace('/', '-').replace('\\', '-').replace(':', '')
    if not slug.startswith('-'):
        slug = '-' + slug
    ci = _write_session_ci(projects_root, slug, sid)
    old_dt = datetime.now(UTC) - timedelta(days=age_days)
    old_ts = old_dt.timestamp()
    (ci / 'metadata.json').write_text(json.dumps({
        'format': 'context-intelligence', 'version': '1.0.0',
        'session_id': sid, 'workspace': 'w', 'parent_id': '',
        'started_at': old_dt.isoformat(), 'status': 'completed',
        'ended_at': old_dt.isoformat(), 'last_event_at': old_dt.isoformat(),
        'working_dir': canonical,
    }), encoding='utf-8')
    ev = ci / 'events.jsonl'
    ev.write_text(
        json.dumps({
            'event': 'llm:request', 'workspace': 'w', 'timestamp': old_dt.isoformat(),
            'data': {'provider': 'openai', 'model': 'm1', 'raw': {'messages': ['R' * 12_000]}},
        }) + '\n'
        + json.dumps({
            'event': 'llm:response', 'workspace': 'w', 'timestamp': old_dt.isoformat(),
            'data': {'provider': 'openai', 'model': 'm1', 'usage': {'input_tokens': 11}, 'raw': {'text': 'S' * 12_000}},
        }) + '\n',
        encoding='utf-8',
    )
    (ci.parent / 'metadata.json').write_text(json.dumps({
        'session_id': sid, 'working_dir': canonical,
        'created': old_dt.isoformat(), 'updated': old_dt.isoformat(),
    }), encoding='utf-8')
    os.utime(ci.parent / 'metadata.json', (old_ts, old_ts))
    os.utime(ci / 'metadata.json', (old_ts, old_ts))
    os.utime(ev, (old_ts, old_ts))

    store = SharedSessionStore(canonical, sid, root=state_root)
    held = store.acquire(app='amplifier-unified')
    held.release()
    for p in state_root.rglob('owner.json'):
        owner = json.loads(p.read_text(encoding='utf-8'))
        owner['acquired_at'] = old_dt.isoformat()
        owner['released_at'] = old_dt.isoformat()
        p.write_text(json.dumps(owner), encoding='utf-8')
    for p in state_root.rglob('*'):
        if p.is_file():
            os.utime(p, (old_ts, old_ts))
    return ev


@pytest.mark.parametrize('event,field,raw_key', [
    ('llm:request', 'request', 'raw'),
    ('llm:response', 'response', 'raw_response'),
])
async def test_externalized_payload_reads_through_event_log_view_and_event_window(tmp_path, monkeypatch, event, field, raw_key):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    ci = _write_session_ci(tmp_path / 'shared' / 'projects', 'p', 's')
    data = await capture(ci, event, {'hello': 'world', 'api_key': 'secret-token'}, raw_key)
    assert raw_key not in data
    assert raw_key in data['provider_payloads']

    node = index(ci, event, data)
    ref = node['_eventFields'][field]
    loaded_text = event_log_view.read_field(ref)
    assert '"hello": "world"' in loaded_text
    assert 'secret-token' not in loaded_text

    # open_record must still require an exact 64-hex digest (never allow None).
    with pytest.raises(ValueError, match='changed'):
        open_record(ref, None)

    session = {'id': 's', 'nativeProject': 'p', 'nativeIdentity': 's', 'workspace': str(tmp_path)}
    win = event_window.read_window(session, window_key='event-window:s:1', cursor_key=b'k' * 32)
    assert win['status'] == 'ready' and len(win['items']) == 1
    item = win['items'][0]
    assert item[field + 'Recording']['sha256'] == data['provider_payloads'][raw_key]['sha256']
    page = event_window.read_field(session, item['_eventFields'][field], offset=0, limit=4096)
    assert '"hello": "world"' in page['text']
    assert 'secret-token' not in page['text']

    # After 12h expiry deletes the payload file, reads fail cleanly with unavailable error.
    payload_file = ci / DIRECTORY / (data['provider_payloads'][raw_key]['sha256'] + '.json')
    payload_file.unlink()
    with pytest.raises(ValueError, match='unavailable'):
        event_log_view.read_field(ref)
    with pytest.raises(ValueError, match='unavailable'):
        event_window.read_field(session, item['_eventFields'][field], offset=0, limit=4096)


async def test_detail_read_enforces_size_budget_for_large_externalized_payloads(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    monkeypatch.setattr(provider_payloads, 'DETAIL_READ_MAX_BYTES', 500)
    ci = _write_session_ci(tmp_path / 'shared' / 'projects', 'p', 's')
    data = await capture(ci, 'llm:request', {'body': 'Z' * 2000}, 'raw')
    node = index(ci, 'llm:request', data)
    ref = node['_eventFields']['request']

    msg = event_log_view.read_field(ref)
    assert 'download the full recording instead' in msg
    assert '"body"' in msg and len(msg) < 900

    session = {'id': 's', 'nativeProject': 'p', 'nativeIdentity': 's', 'workspace': str(tmp_path)}
    win = event_window.read_window(session, window_key='event-window:s:1', cursor_key=b'k' * 32)
    page = event_window.read_field(session, win['items'][0]['_eventFields']['request'], offset=0, limit=4096)
    assert 'download the full recording instead' in page['text']
    assert '"body"' in page['text'] and page['total'] < 900


async def test_preserved_request_scalars_are_redacted_and_forged_provider_payloads_always_stripped(tmp_path, monkeypatch):
    monkeypatch.setenv('SYNTHETIC_SECRET_TOKEN', 'super-secret-value-12345')
    hooks, capabilities, records = HookRegistry(), {}, []
    coordinator = SimpleNamespace(
        hooks=hooks,
        get_capability=capabilities.get,
        register_capability=lambda k, v: capabilities.update({k: v}),
    )

    async def record(event, data):
        records.append(data)
        return HookResult()

    hooks.register('llm:request', record, priority=100)
    install_request_redaction(coordinator, directory=tmp_path)

    # 1. Secret in scalar wire fields must be redacted in emitted event.
    await hooks.emit('llm:request', {
        'provider': 'openai',
        'raw': {
            'purpose': 'run with super-secret-value-12345',
            'tool_choice': 'api_key="inline-secret"',
            'thinking': {'display': 'super-secret-value-12345'},
            'reasoning': {'effort': 'super-secret-value-12345'},
            'messages': [{'role': 'user', 'content': 'hi'}],
        },
    })
    ev_json = json.dumps(records[0])
    assert 'super-secret-value-12345' not in ev_json
    assert 'inline-secret' not in ev_json
    assert records[0]['message_count'] == 1

    # 2. Metadata-only event (no raw keys) must STILL strip forged provider_payloads.
    await hooks.emit('llm:request', {
        'provider': 'openai',
        'message_count': 1,
        'provider_payloads': {'raw': {'sha256': 'a' * 64, 'bytes': 10, 'redacted': True, 'truncated': False}},
    })
    assert 'provider_payloads' not in records[1]


def test_prune_provider_payloads_enforces_owned_names_locks_symlinks_and_cursor(tmp_path):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    ci1 = _write_session_ci(projects, '-proj', 'sess-1')
    ci2 = _write_session_ci(projects, '-proj', 'sess-2')
    now = 1_800_000_000.0

    old_info = save(ci1, {'body': 'old-' + 'x' * 500})
    fresh_info = save(ci1, {'body': 'fresh-' + 'y' * 500})
    old_path = ci1 / DIRECTORY / (old_info['sha256'] + '.json')
    fresh_path = ci1 / DIRECTORY / (fresh_info['sha256'] + '.json')

    owned_tmp = ci1 / DIRECTORY / (TEMP_PREFIX + 'orphaned' + TEMP_SUFFIX)
    owned_tmp.write_bytes(b'partial')
    # Unowned files must NEVER be deleted even when aged.
    unowned_json = ci1 / DIRECTORY / 'user-notes.json'
    unowned_json.write_text('keep')
    unowned_tmp = ci1 / DIRECTORY / 'tmp_other'
    unowned_tmp.write_text('keep')

    outside = tmp_path / 'outside.json'
    outside.write_text('keep-me')
    link_path = ci1 / DIRECTORY / ('a' * 64 + '.json')
    link_path.symlink_to(outside)

    old_info2 = save(ci2, {'body': 'old2-' + 'z' * 500})
    old_path2 = ci2 / DIRECTORY / (old_info2['sha256'] + '.json')

    for p in (old_path, owned_tmp, unowned_json, unowned_tmp, old_path2):
        os.utime(p, (now - 13 * 3600, now - 13 * 3600))
    os.utime(fresh_path, (now - 2 * 3600, now - 2 * 3600))

    # Hold lock on sess-2 so only sess-1 is pruned on pass 1.
    with FileLock(str(ci2 / DIRECTORY / LOCK_NAME)):
        res1 = prune_provider_payloads(projects, home=home, max_age_hours=DEFAULT_KEEP_HOURS, now=now)
    assert res1['removed'] == 2
    assert res1['reclaimedBytes'] == old_info['bytes'] + len(b'partial')
    assert not old_path.exists() and not owned_tmp.exists()
    assert fresh_path.exists() and unowned_json.exists() and unowned_tmp.exists()
    assert outside.exists() and outside.read_text() == 'keep-me' and link_path.is_symlink()
    assert old_path2.exists(), 'Locked directory must be skipped safely'

    # After lock release, pass 2 reclaims sess-2.
    res2 = prune_provider_payloads(projects, home=home, max_age_hours=DEFAULT_KEEP_HOURS, now=now)
    assert res2['removed'] == 1
    assert not old_path2.exists()


@pytest.mark.skipif(os.name == 'nt', reason='context_intelligence.prune inactive_only requires POSIX execution locks')
def test_strip_aged_inline_delegates_to_ci_prune_and_protects_diagnostics_and_locks(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    state_root = tmp_path / 'state'
    state_root.mkdir(mode=0o700)

    workspace = tmp_path / 'work'
    workspace.mkdir()

    # 1. Eligible aged inactive root session.
    ev_ok = _create_inactive_root_fixture(projects, state_root, workspace, '11111111-1111-4111-8111-111111111111')
    # 2. Aged session referenced by diagnostics/events.sqlite3 -> MUST be skipped.
    ev_diag = _create_inactive_root_fixture(projects, state_root, workspace, '22222222-2222-4222-8222-222222222222')
    # 3. Aged session with active .unified-append.lock -> MUST be skipped.
    ev_locked = _create_inactive_root_fixture(projects, state_root, workspace, '33333333-3333-4333-8333-333333333333')
    # 4. Aged session in active_session_ids -> MUST be skipped.
    ev_active = _create_inactive_root_fixture(projects, state_root, workspace, '44444444-4444-4444-8444-444444444444')
    # 5. Clean aged session with NO raw fields -> scanned once, then cached so pass 2 never calls prune_file.
    ev_clean = _create_inactive_root_fixture(projects, state_root, workspace, '55555555-5555-4555-8555-555555555555')
    old_dt = datetime.now(UTC) - timedelta(days=3)
    old_ts = old_dt.timestamp()
    ev_clean.write_text(json.dumps({
        'event': 'tool:post', 'workspace': 'w', 'timestamp': old_dt.isoformat(),
        'data': {'tool_name': 'read_file', 'result': 'clean'},
    }) + '\n', encoding='utf-8')
    os.utime(ev_clean, (old_ts, old_ts))

    # Populate diagnostics/events.sqlite3 referencing ev_diag.
    diag_dir = home / 'diagnostics'
    diag_dir.mkdir()
    with sqlite3.connect(diag_dir / 'events.sqlite3') as db:
        db.execute('CREATE TABLE records(id TEXT PRIMARY KEY, data TEXT)')
        db.execute('INSERT INTO records VALUES(?, ?)', ('r1', json.dumps({'$event': str(ev_diag), 'offset': 0})))
        db.commit()

    # Fail-closed when active_session_ids is None.
    assert strip_aged_inline_provider_payloads(home, projects, None, state_root=state_root)['removed'] == 0

    with FileLock(str(ev_locked.parent / '.unified-append.lock')):
        res = strip_aged_inline_provider_payloads(
            home, projects, {'44444444-4444-4444-8444-444444444444'},
            max_age_hours=12, state_root=state_root,
        )

    assert res['removed'] == 1
    assert res['reclaimedBytes'] > 10_000

    # ev_ok was pruned via context_intelligence.prune (llm:request raw stripped, response & usage intact).
    ok_lines = [json.loads(line) for line in ev_ok.read_text(encoding='utf-8').splitlines()]
    assert len(ok_lines) == 2
    assert 'raw' not in ok_lines[0]['data']
    assert ok_lines[1]['data']['usage'] == {'input_tokens': 11}
    # Diagnostics-referenced, append-locked, and active sessions remain untouched.
    assert 'R' * 100 in ev_diag.read_text(encoding='utf-8')
    assert 'R' * 100 in ev_locked.read_text(encoding='utf-8')
    assert 'R' * 100 in ev_active.read_text(encoding='utf-8')

    # Pass 2: ev_ok (has prune receipt) and ev_clean (cached clean stamp) must NOT invoke prune_file again.
    called: list[Path] = []
    import context_intelligence.prune as ci_prune
    orig_prune = ci_prune.prune_file

    def spy_prune(path, req, **kw):
        called.append(path)
        return orig_prune(path, req, **kw)

    monkeypatch.setattr(ci_prune, 'prune_file', spy_prune)
    with FileLock(str(ev_locked.parent / '.unified-append.lock')):
        res2 = strip_aged_inline_provider_payloads(
            home, projects, {'44444444-4444-4444-8444-444444444444'},
            max_age_hours=12, state_root=state_root,
        )
    assert res2['removed'] == 0
    assert called == [], f'Clean and already-pruned logs must be skipped without calling prune_file: {called}'

    # Starved pass (already past deadline) must NOT wipe the clean-stamp cache.
    res_starved = strip_aged_inline_provider_payloads(
        home, projects, {'44444444-4444-4444-8444-444444444444'},
        max_age_hours=12, deadline=0.0, state_root=state_root,
    )
    assert res_starved['removed'] == 0
    with FileLock(str(ev_locked.parent / '.unified-append.lock')):
        strip_aged_inline_provider_payloads(
            home, projects, {'44444444-4444-4444-8444-444444444444'},
            max_age_hours=12, state_root=state_root,
        )
    assert called == [], 'Starved pass must not wipe clean-scan stamps'

    # Context Intelligence run_scheduled remains 100% compatible (exit_code == 0) after Unified prune.
    monkeypatch.setattr(ci_prune, 'prune_file', orig_prune)
    sched_dir = tmp_path / 'ci-sched'
    sched_dir.mkdir(mode=0o700)
    sched_cfg = sched_dir / 'schedule.json'
    sched_cfg.write_text(json.dumps(ci_prune.ScheduleConfig(
        root=projects, state_root=state_root, older_than='12h', min_inactive='1d', min_idle='12h',
    ).to_dict()), encoding='utf-8')
    os.chmod(sched_cfg, 0o600)
    sched_res = ci_prune.run_scheduled(sched_cfg, dry_run=False)
    assert sched_res['exit_code'] == 0, f'CI run_scheduled must stay compatible: {sched_res}'


@pytest.mark.skipif(os.name == 'nt', reason='context_intelligence.prune inactive_only requires POSIX execution locks')
def test_over_budget_first_session_advances_cursor_and_does_not_starve_later_sessions(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    state_root = tmp_path / 'state'
    state_root.mkdir(mode=0o700)
    workspace = tmp_path / 'work'
    workspace.mkdir()

    ev1 = _create_inactive_root_fixture(projects, state_root, workspace, '11111111-1111-4111-8111-111111111111')
    ev2 = _create_inactive_root_fixture(projects, state_root, workspace, '22222222-2222-4222-8222-222222222222')

    import context_intelligence.prune as ci_prune
    orig_prune = ci_prune.prune_file

    def budget_fail_first(path, req, **kw):
        if path == ev1:
            return ci_prune.FileResult(path, status='error', reason='housekeeping-budget-exceeded')
        return orig_prune(path, req, **kw)

    monkeypatch.setattr(ci_prune, 'prune_file', budget_fail_first)

    r1 = strip_aged_inline_provider_payloads(home, projects, set(), max_age_hours=12, state_root=state_root)
    assert r1['removed'] == 0 and r1['moreWork'] is True
    assert 'R' * 100 in ev1.read_text(encoding='utf-8')

    # Pass 2 resumes past ev1 and prunes ev2 without starving it.
    r2 = strip_aged_inline_provider_payloads(home, projects, set(), max_age_hours=12, state_root=state_root)
    assert r2['removed'] == 1
    assert 'raw' not in json.loads(ev2.read_text(encoding='utf-8').splitlines()[0])['data']


@pytest.mark.skipif(os.name == 'nt', reason='context_intelligence.prune inactive_only requires POSIX execution locks')
def test_deadline_expiry_after_ci_receipt_publication_still_completes_replacement(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    state_root = tmp_path / 'state'
    state_root.mkdir(mode=0o700)
    workspace = tmp_path / 'work'
    workspace.mkdir()

    # Session 1 is idle 18h (between 12h cutoff and 24h min_inactive) -> quick CI refusal.
    _create_inactive_root_fixture(projects, state_root, workspace, '11111111-1111-4111-8111-111111111111', age_days=0)
    ci1_dt = datetime.now(UTC) - timedelta(hours=18)
    ci1_ts = ci1_dt.timestamp()
    for p in (projects.rglob('*')):
        if '11111111-1111-4111-8111-111111111111' in str(p) and p.is_file():
            os.utime(p, (ci1_ts, ci1_ts))

    # Session 2 is 3d inactive -> eligible; advance monotonic clock right after receipt publication.
    ev2 = _create_inactive_root_fixture(projects, state_root, workspace, '22222222-2222-4222-8222-222222222222', age_days=3)

    from context_intelligence.prune import storage as ci_storage

    from amplifier_web import provider_payload_housekeeping as pph

    fake_now = [100.0]
    monkeypatch.setattr(pph.time, 'monotonic', lambda: fake_now[0])
    orig_publish = ci_storage._publish_receipt

    def expire_clock_after_receipt(*args, **kwargs):
        out = orig_publish(*args, **kwargs)
        # Jump well past both the slice deadline and the 20s per-file ceiling.
        fake_now[0] = 500.0
        return out

    monkeypatch.setattr(ci_storage, '_publish_receipt', expire_clock_after_receipt)

    res = strip_aged_inline_provider_payloads(
        home, projects, set(), max_age_hours=12, deadline=104.0, state_root=state_root,
    )
    assert res['removed'] == 1
    assert 'raw' not in json.loads(ev2.read_text(encoding='utf-8').splitlines()[0])['data']
    assert 'R' * 100 not in ev2.read_text(encoding='utf-8')


def test_prefix_sibling_projects_are_not_skipped_across_cursor_resume(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    home.mkdir()
    projects = tmp_path / 'projects'
    now = 1_800_000_000.0
    expired_paths: dict[str, Path] = {}
    for slug in ('-work', '-work-sub', '-z'):
        ci = _write_session_ci(projects, slug, 's1')
        info = save(ci, {'slug': slug, 'data': 'X' * 100})
        p = ci / DIRECTORY / (info['sha256'] + '.json')
        os.utime(p, (now - 24 * 3600, now - 24 * 3600))
        expired_paths[slug] = p

    # Force a deadline stop right after the first project (-work/s1) completes.
    from amplifier_web import provider_payload_housekeeping as pph
    real_prune_dir = pph._prune_payloads_dir
    calls = 0
    fake_now = [100.0]
    monkeypatch.setattr(pph.time, 'monotonic', lambda: fake_now[0])

    def stop_after_one(payloads_dir, cutoff, tmp_cutoff, deadline):
        nonlocal calls
        calls += 1
        out = real_prune_dir(payloads_dir, cutoff, tmp_cutoff, deadline)
        if calls == 1:
            fake_now[0] = deadline + 1.0
        return out

    monkeypatch.setattr(pph, '_prune_payloads_dir', stop_after_one)

    r1 = prune_provider_payloads(projects, home=home, max_age_hours=12, now=now, deadline=105.0)
    assert r1['removed'] == 1 and r1['moreWork'] is True
    assert not expired_paths['-work'].exists()
    assert expired_paths['-work-sub'].exists() and expired_paths['-z'].exists()

    # Pass 2 resumes after ('-work', 's1') and MUST visit '-work-sub' as well as '-z'.
    fake_now[0] = 200.0
    r2 = prune_provider_payloads(projects, home=home, max_age_hours=12, now=now, deadline=205.0)
    assert r2['removed'] == 2 and r2['moreWork'] is False
    assert not expired_paths['-work-sub'].exists()
    assert not expired_paths['-z'].exists()


async def test_storage_cleanup_provider_payload_keep_hours_defaults_save_and_preset(tmp_path, monkeypatch):
    manager, _, _ = manager_fixture(tmp_path, monkeypatch)
    app = manager.service
    app.data_dir = manager.home
    app.update_manager = manager
    app.db = sqlite3.connect(':memory:')
    app.db.execute('CREATE TABLE commands(id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT)')
    app.lock = asyncio.Lock()
    app.smart_tools = SimpleNamespace(state={'installations': [], 'servers': []})
    app.operations = SimpleNamespace(expire_outputs=AsyncMock(return_value={'expired': 0, 'nextCursor': None}))
    manager.wakeup = asyncio.Event()

    # Fresh install defaults to 12h.
    assert storage_cleanup.policy(app)['providerPayloadKeepHours'] == 12

    # Legacy saved policy without key inherits 12h automatically.
    storage_cleanup.store(app, storage_cleanup.POLICY, {
        'revision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
    })
    assert storage_cleanup.policy(app)['providerPayloadKeepHours'] == 12

    # Save custom hours, then applyPreset preserves custom hours.
    r1 = await storage_cleanup.dispatch(app, 'storage.cleanup.save', {
        'expectedRevision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
        'providerPayloadKeepHours': 6,
    }, 'ui', 'save-6h')
    assert r1['result']['policy']['providerPayloadKeepHours'] == 6

    r2 = await storage_cleanup.dispatch(app, 'storage.cleanup.applyPreset', {
        'expectedRevision': 3, 'preset': 'temporary-test-workspaces',
    }, 'ui', 'preset-1')
    assert r2['result']['policy']['providerPayloadKeepHours'] == 6

    # Explicit None disables provider payload expiry and survives save with omitted field.
    r3 = await storage_cleanup.dispatch(app, 'storage.cleanup.save', {
        'expectedRevision': 4, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
        'providerPayloadKeepHours': None,
    }, 'ui', 'save-none')
    assert r3['result']['policy']['providerPayloadKeepHours'] is None

    r4 = await storage_cleanup.dispatch(app, 'storage.cleanup.save', {
        'expectedRevision': 5, 'enabled': True, 'keepDays': 14, 'maxUnusedBytes': 10 * 1024**3,
    }, 'ui', 'save-omit')
    assert r4['result']['policy']['providerPayloadKeepHours'] is None
