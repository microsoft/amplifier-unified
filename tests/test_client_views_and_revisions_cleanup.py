"""Tests for 30d disconnected client_views pruning, 32-byte saved_raw_digest, and 7d history-revision compaction."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_update_retention import manager_fixture

from amplifier_web import app_housekeeping, storage_cleanup
from amplifier_web.client_views import ClientViews


def _make_service(db: sqlite3.Connection):
    return SimpleNamespace(
        db=db,
        _state={'view': {}, 'sessions': [], 'canvasArtifacts': []},
        queue_clients={},
        _client_snapshots={},
        _client_snapshot_preferences={},
        ink_overlay=SimpleNamespace(_subscribers={}, reconcile_client=lambda _cid: None),
        computer_visual=SimpleNamespace(reconcile=lambda _cid: None),
    )


def test_client_views_uses_32_byte_raw_digests_and_preserves_dirty_detection():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    now = 1_800_000_000.0
    record = {'kind': 'web', 'view': {'navAge': '7d'}, 'canvas': {}, 'canvasTabs': {}, 'updatedAt': now}
    db.execute('INSERT INTO client_views VALUES (?, ?)', ('c1', json.dumps(record)))
    db.commit()

    views = ClientViews(_make_service(db))
    assert isinstance(views.saved_raw_digest['c1'], bytes)
    assert len(views.saved_raw_digest['c1']) == 32
    assert not hasattr(views, 'saved_raw')

    # False-dirty read clears cleanly via digest match without churning updatedAt.
    views.dirty.add('c1')
    assert views.has_unsaved_changes() is False
    assert 'c1' not in views.dirty
    assert views.records['c1']['updatedAt'] == now

    # Genuine mutation is detected and refreshes updatedAt on save.
    views.records['c1']['view']['navAge'] = 'all'
    views.dirty.add('c1')
    assert views.has_unsaved_changes() is True
    views.save('c1')
    db.commit()
    assert views.has_unsaved_changes() is False
    assert views.records['c1']['updatedAt'] != now


def test_client_views_prune_stale_refreshes_on_draft_protects_bound_streams_and_never_empties():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    now = 1_800_000_000.0
    old_ts = now - 45 * 86400
    fresh_ts = now - 5 * 86400

    rows = {
        'stale-dead': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-connected': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-ink': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-bound': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-dirty': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-drafted': {'kind': 'web', 'view': {}, 'canvas': {}, 'drafts': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'stale-qattach': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True, 'questionAttachments': {'q1': ['a']}},
        'stale-qattach-leaf': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True, 'questionAttachmentClientId': 'stale-qattach'},
        'stale-no-ts': {'kind': 'web', 'view': {}, 'canvas': {}, 'activityTracked': True},
        'stale-custodian': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'activityTracked': True},
        'fresh-resumer': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': fresh_ts, 'activityTracked': True, 'questionAttachmentClientId': 'stale-custodian'},
    }
    for cid, payload in rows.items():
        db.execute('INSERT INTO client_views VALUES (?, ?)', (cid, json.dumps(payload)))
    db.commit()

    svc = _make_service(db)
    svc.queue_clients[object()] = 'stale-connected'
    # Match production ink_overlay._subscribers shape: {queue: {'client_id': cid}}.
    svc.ink_overlay._subscribers[object()] = {'client_id': 'stale-ink'}
    svc._client_snapshots['stale-dead'] = {'revision': 1}
    svc._client_snapshot_preferences['stale-dead'] = {'pref': 1}
    views = ClientViews(svc)
    views.dirty.add('stale-dirty')

    # Long-lived 45-day-old client saves a new draft before disconnecting -> MUST survive prune.
    with views.bind('stale-drafted'):
        views.draft('sess-1', 'important unsent draft')
    views.save('stale-drafted')
    db.commit()

    # Startup grace period protects disconnected records immediately after boot.
    assert views.prune_stale(max_age_days=30, now=now, startup_grace_seconds=300) == {'removed': 0, 'reclaimedBytes': 0}
    assert views.prune_stale(max_age_days=None, now=now, startup_grace_seconds=0) == {'removed': 0, 'reclaimedBytes': 0}

    # In-flight bound client (without any SSE stream) must remain protected.
    with views.bind('stale-bound'):
        res = views.prune_stale(max_age_days=30, now=now, startup_grace_seconds=0)

    assert res['removed'] == 1
    assert res['reclaimedBytes'] > 0
    assert 'stale-dead' not in views.records
    assert 'stale-dead' not in views.saved
    assert 'stale-dead' not in views.saved_raw_digest
    assert 'stale-dead' not in svc._client_snapshots
    assert 'stale-dead' not in svc._client_snapshot_preferences
    assert views.records['stale-drafted']['drafts']['sess-1'] == 'important unsent draft'

    remaining_db = {r[0] for r in db.execute('SELECT id FROM client_views').fetchall()}
    assert remaining_db == {
        'stale-connected', 'stale-ink', 'stale-bound', 'stale-dirty', 'stale-drafted',
        'stale-qattach', 'stale-qattach-leaf', 'stale-no-ts', 'stale-custodian', 'fresh-resumer',
    }


def test_pre_upgrade_client_views_protected_by_activity_baseline_until_30d_after_upgrade():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    upgrade_now = time.time()
    # Pre-upgrade rows have NO activityTracked flag and old creation updatedAt (35d ago).
    db.execute('INSERT INTO client_views VALUES (?, ?)', ('legacy-a', json.dumps({'kind': 'web', 'view': {}, 'canvas': {}, 'drafts': {'s': 'recent draft'}, 'updatedAt': upgrade_now - 35 * 86400})))
    db.execute('INSERT INTO client_views VALUES (?, ?)', ('legacy-b', json.dumps({'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': upgrade_now - 50 * 86400})))
    db.commit()

    views = ClientViews(_make_service(db))
    assert not db.in_transaction
    # Immediately after upgrade (past startup grace): baseline protects pre-upgrade rows!
    assert views.prune_stale(max_age_days=30, now=upgrade_now + 600, startup_grace_seconds=0) == {'removed': 0, 'reclaimedBytes': 0}
    assert views.records['legacy-a']['drafts']['s'] == 'recent draft'
    # 31 days after upgrade: untouched pre-upgrade rows prune cleanly (keeping newest 1).
    res = views.prune_stale(max_age_days=30, now=upgrade_now + 31 * 86400, startup_grace_seconds=0)
    assert res['removed'] == 1
    assert list(views.records.keys()) == ['legacy-b'] or list(views.records.keys()) == ['legacy-a']


def test_client_views_prune_stale_never_empties_table():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    now = 1_800_000_000.0
    db.execute('INSERT INTO client_views VALUES (?, ?)', ('older', json.dumps({'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': now - 90 * 86400, 'activityTracked': True})))
    db.execute('INSERT INTO client_views VALUES (?, ?)', ('newer', json.dumps({'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': now - 40 * 86400, 'activityTracked': True})))
    db.commit()

    views = ClientViews(_make_service(db))
    res = views.prune_stale(max_age_days=30, now=now, startup_grace_seconds=0)
    assert res['removed'] == 1
    assert list(views.records.keys()) == ['newer']
    assert [r[0] for r in db.execute('SELECT id FROM client_views').fetchall()] == ['newer']
    # A second pass keeps the single remaining record so legacy pre-client fallback never reopens.
    assert views.prune_stale(max_age_days=30, now=now, startup_grace_seconds=0) == {'removed': 0, 'reclaimedBytes': 0}


def _write_revision_file(rev_dir: Path, op_id: str, phase, *, payload_size: int = 8000, mtime: float) -> Path:
    rev_dir.mkdir(parents=True, exist_ok=True)
    p = rev_dir / (hashlib.sha256(op_id.encode()).hexdigest() + '.json')
    p.write_text(json.dumps({
        'phase': phase,
        'messageId': 'msg-1',
        'operationId': op_id,
        'contextBefore': ['X' * payload_size],
        'visibleBefore': ['Y' * payload_size],
    }), encoding='utf-8')
    os.utime(p, (mtime, mtime))
    return p


def test_compact_settled_history_revisions_compacts_aged_and_preserves_guards(tmp_path):
    home = tmp_path / 'app'
    now = 1_800_000_000.0
    old_ts = now - 10 * 86400
    fresh_ts = now - 2 * 86400

    # 1. Aged committed revision -> compacted to tiny no-replay tombstone.
    s_ok = home / 'sessions' / 'sess-ok'
    f_ok = _write_revision_file(s_ok / 'history-revisions', 'op-ok', 'committed', mtime=old_ts)
    # 2. Fresh committed revision (<7d) -> untouched.
    f_fresh = _write_revision_file(s_ok / 'history-revisions', 'op-fresh', 'committed', mtime=fresh_ts)
    # 3. Aged prepared (unsettled) revision -> untouched.
    f_prep = _write_revision_file(s_ok / 'history-revisions', 'op-prep', 'prepared', mtime=old_ts)
    # 4. Malformed receipt with non-string phase -> fails closed without crashing sweep.
    f_bad = _write_revision_file(s_ok / 'history-revisions', 'op-bad', ['committed'], mtime=old_ts)
    # 5. Aged session with pending-history-edit.json -> untouched.
    s_pend = home / 'sessions' / 'sess-pending'
    f_pend = _write_revision_file(s_pend / 'history-revisions', 'op-pend', 'committed', mtime=old_ts)
    (s_pend / 'pending-history-edit.json').write_text('{"operationId":"op-pend"}', encoding='utf-8')
    # 6. Aged active session -> untouched.
    s_act = home / 'sessions' / 'sess-active'
    f_act = _write_revision_file(s_act / 'history-revisions', 'op-act', 'committed', mtime=old_ts)
    # 7. Aged working-edit session -> untouched.
    s_work = home / 'sessions' / 'sess-working'
    f_work = _write_revision_file(s_work / 'history-revisions', 'op-work', 'committed', mtime=old_ts)
    # 8. Symlinked file -> untouched.
    outside = tmp_path / 'outside.json'
    outside.write_text(json.dumps({'phase': 'committed', 'messageId': 'm', 'operationId': 'o', 'pad': 'Z' * 8000}), encoding='utf-8')
    link_file = s_ok / 'history-revisions' / ('b' * 64 + '.json')
    link_file.symlink_to(outside)

    # Fail-closed when active_session_ids or working_edit_sessions is None.
    assert app_housekeeping.compact_settled_history_revisions(home, None, set(), now=now)['removed'] == 0
    assert app_housekeeping.compact_settled_history_revisions(home, set(), None, now=now)['removed'] == 0

    before_size = f_ok.stat().st_size
    res = app_housekeeping.compact_settled_history_revisions(
        home, {'sess-active'}, {'sess-working'}, max_age_days=7, now=now,
    )
    assert res['removed'] == 1
    assert res['reclaimedBytes'] > 15_000
    assert f_ok.exists() and f_ok.stat().st_size < 300 and f_ok.stat().st_size < before_size
    assert abs(f_ok.stat().st_mtime - old_ts) < 0.01
    tomb = json.loads(f_ok.read_text(encoding='utf-8'))
    assert tomb['phase'] == 'committed' and tomb['operationId'] == 'op-ok' and tomb['bodyExpired'] is True

    # Protected and malformed files stay untouched.
    for p in (f_fresh, f_prep, f_bad, f_pend, f_act, f_work):
        assert p.stat().st_size > 15_000
    assert outside.stat().st_size > 7000 and link_file.is_symlink()

    # Second pass skips already-compacted tombstone cleanly.
    res2 = app_housekeeping.compact_settled_history_revisions(
        home, {'sess-active'}, {'sess-working'}, max_age_days=7, now=now,
    )
    assert res2 == {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}


def test_compact_settled_history_revisions_uses_bounded_memory_and_resumable_cursor(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    now = 1_800_000_000.0
    old_ts = now - 10 * 86400

    # Write 16 MiB settled and 16 MiB prepared revision files to prove O(1) peak memory.
    f_big_settled = _write_revision_file(
        home / 'sessions' / 'sess-a' / 'history-revisions', 'op-big-1', 'committed',
        payload_size=8 * 1024 * 1024, mtime=old_ts,
    )
    f_big_prepared = _write_revision_file(
        home / 'sessions' / 'sess-a' / 'history-revisions', 'op-big-2', 'prepared',
        payload_size=8 * 1024 * 1024, mtime=old_ts,
    )
    f_second_sess = _write_revision_file(
        home / 'sessions' / 'sess-b' / 'history-revisions', 'op-b', 'aborted',
        payload_size=8000, mtime=old_ts,
    )

    # Force a deadline expiry right after sess-a finishes so sess-b requires cursor resume.
    fake_clock = [100.0]
    monkeypatch.setattr(app_housekeeping.time, 'monotonic', lambda: fake_clock[0])
    real_replace = os.replace

    def expire_after_first_replace(src, dst):
        out = real_replace(src, dst)
        if dst == f_big_settled:
            fake_clock[0] = 200.0
        return out

    monkeypatch.setattr(os, 'replace', expire_after_first_replace)

    tracemalloc.start()
    try:
        r1 = app_housekeeping.compact_settled_history_revisions(
            home, set(), set(), max_age_days=7, now=now, deadline=105.0,
        )
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert r1['removed'] == 1 and r1['moreWork'] is True
    assert peak < 1024 * 1024, f'Header-only compaction must use <1 MiB peak memory, got {peak:,} bytes'
    assert f_big_settled.stat().st_size < 300
    assert f_big_prepared.stat().st_size > 16 * 1024 * 1024
    assert f_second_sess.stat().st_size > 15_000

    # Pass 2 resumes from saved session cursor and compacts sess-b.
    monkeypatch.setattr(os, 'replace', real_replace)
    fake_clock[0] = 300.0
    r2 = app_housekeeping.compact_settled_history_revisions(
        home, set(), set(), max_age_days=7, now=now, deadline=305.0,
    )
    assert r2['removed'] == 1 and r2['moreWork'] is False
    assert f_second_sess.stat().st_size < 300


async def test_storage_cleanup_defaults_save_and_preset_for_client_views_and_revisions(tmp_path, monkeypatch):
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

    assert storage_cleanup.policy(app)['historyRevisionKeepDays'] == 7
    assert storage_cleanup.policy(app)['clientViewKeepDays'] == 30
    storage_cleanup.store(app, storage_cleanup.POLICY, {
        'revision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
    })
    assert storage_cleanup.policy(app)['historyRevisionKeepDays'] == 7
    assert storage_cleanup.policy(app)['clientViewKeepDays'] == 30

    r1 = await storage_cleanup.dispatch(app, 'storage.cleanup.save', {
        'expectedRevision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
        'historyRevisionKeepDays': 14, 'clientViewKeepDays': 60,
    }, 'ui', 'save-custom')
    assert r1['result']['policy']['historyRevisionKeepDays'] == 14
    assert r1['result']['policy']['clientViewKeepDays'] == 60

    r2 = await storage_cleanup.dispatch(app, 'storage.cleanup.applyPreset', {
        'expectedRevision': 3, 'preset': 'temporary-operation-output',
    }, 'ui', 'preset-preserve')
    assert r2['result']['policy']['historyRevisionKeepDays'] == 14
    assert r2['result']['policy']['clientViewKeepDays'] == 60

    r3 = await storage_cleanup.dispatch(app, 'storage.cleanup.save', {
        'expectedRevision': 4, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
        'historyRevisionKeepDays': None, 'clientViewKeepDays': None,
    }, 'ui', 'save-disable')
    assert r3['result']['policy']['historyRevisionKeepDays'] is None
    assert r3['result']['policy']['clientViewKeepDays'] is None


def test_compact_settled_history_revisions_intrasession_cursor_completes_all_files(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    now = 1_800_000_000.0
    old_ts = now - 10 * 86400

    all_files = []
    for sid in ('sess-1', 'sess-2'):
        for idx in range(3):
            all_files.append(_write_revision_file(
                home / 'sessions' / sid / 'history-revisions', f'{sid}-op-{idx}', 'committed',
                payload_size=4000, mtime=old_ts,
            ))

    # Interrupt after EVERY single compacted file to prove intra-session cursor resumes cleanly.
    fake_clock = [100.0]
    monkeypatch.setattr(app_housekeeping.time, 'monotonic', lambda: fake_clock[0])
    real_replace = os.replace

    def expire_on_each_replace(src, dst):
        out = real_replace(src, dst)
        if dst in all_files:
            fake_clock[0] += 100.0
        return out

    monkeypatch.setattr(os, 'replace', expire_on_each_replace)

    total_compacted = 0
    for _ in range(10):
        cur = fake_clock[0]
        r = app_housekeeping.compact_settled_history_revisions(
            home, set(), set(), max_age_days=7, now=now, deadline=cur + 5.0,
        )
        total_compacted += r['removed']
        if not r['moreWork']:
            break
    assert total_compacted == 6
    assert all(p.stat().st_size < 300 for p in all_files)


def test_completed_session_cursor_skips_rescanning_completed_session_directory(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    now = 1_800_000_000.0
    old_ts = now - 10 * 86400

    f_a = _write_revision_file(
        home / 'sessions' / 'sess-a' / 'history-revisions', 'op-a', 'committed',
        payload_size=4000, mtime=old_ts,
    )
    f_b = _write_revision_file(
        home / 'sessions' / 'sess-b' / 'history-revisions', 'op-b', 'committed',
        payload_size=4000, mtime=old_ts,
    )

    app_housekeeping._save_rev_cursor(home, ('sess-a', app_housekeeping._SESSION_DONE_SENTINEL))
    scanned_dirs = []
    real_scandir = os.scandir

    def spy_scandir(path):
        scanned_dirs.append(str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, 'scandir', spy_scandir)
    res = app_housekeeping.compact_settled_history_revisions(home, set(), set(), max_age_days=7, now=now)
    assert res['removed'] == 1 and res['moreWork'] is False and res['reclaimedBytes'] > 6000
    assert f_b.stat().st_size < 300
    assert f_a.stat().st_size > 6000
    assert not any('sess-a' in d for d in scanned_dirs)


async def test_revoked_authority_prevents_client_view_prune_and_housekeeping(tmp_path, monkeypatch):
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

    prune_calls = []
    hk_calls = []
    app.clients = SimpleNamespace(prune_stale=lambda **kw: prune_calls.append(kw) or {'removed': 0, 'reclaimedBytes': 0})

    async def fake_hk(*args, **kwargs):
        hk_calls.append(1)
        return {'removed': 0, 'reclaimedBytes': 0, 'categories': {}}

    monkeypatch.setattr(app_housekeeping, 'run', fake_hk)

    # Allow initial checks in storage_cleanup.run(), then revoke authority right before client_views/housekeeping.
    check_calls = [0]

    def revoke_on_third_check(_app, _auth):
        check_calls[0] += 1
        if check_calls[0] >= 3:
            raise ValueError('Cleanup authority changed or its work was stopped. No further removals were started.')

    monkeypatch.setattr(storage_cleanup, 'check', revoke_on_third_check)
    try:
        await storage_cleanup.run(app, 'revoked-run', authority={'sessionId': 's1'})
    except ValueError as exc:
        assert 'authority changed' in str(exc).lower()
    assert prune_calls == []
    assert hk_calls == []
