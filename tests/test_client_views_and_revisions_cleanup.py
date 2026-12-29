"""Tests for 30d disconnected client_views pruning, 32-byte saved_raw_digest, and 7d history-revision compaction."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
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

    # False-dirty read clears cleanly via digest match.
    views.dirty.add('c1')
    assert views.has_unsaved_changes() is False
    assert 'c1' not in views.dirty

    # Genuine mutation is detected and persists cleanly.
    views.records['c1']['view']['navAge'] = 'all'
    views.dirty.add('c1')
    assert views.has_unsaved_changes() is True
    views.save('c1')
    db.commit()
    assert views.has_unsaved_changes() is False


def test_client_views_prune_stale_protects_live_dirty_attachments_and_custodian_chain():
    db = sqlite3.connect(':memory:')
    db.execute('CREATE TABLE client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)')
    now = 1_800_000_000.0
    old_ts = now - 45 * 86400
    fresh_ts = now - 5 * 86400

    rows = {
        'stale-dead': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts},
        'stale-connected': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts},
        'stale-dirty': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts},
        'stale-qattach': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts, 'questionAttachments': {'q1': ['a']}},
        'stale-no-ts': {'kind': 'web', 'view': {}, 'canvas': {}},
        'stale-custodian': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': old_ts},
        'fresh-resumer': {'kind': 'web', 'view': {}, 'canvas': {}, 'updatedAt': fresh_ts, 'questionAttachmentClientId': 'stale-custodian'},
    }
    for cid, payload in rows.items():
        db.execute('INSERT INTO client_views VALUES (?, ?)', (cid, json.dumps(payload)))
    db.commit()

    svc = _make_service(db)
    svc.queue_clients[object()] = 'stale-connected'
    svc._client_snapshots[('stale-dead', 1)] = {'revision': 1}
    views = ClientViews(svc)
    views.dirty.add('stale-dirty')

    # Disabled when max_age_days is None.
    assert views.prune_stale(max_age_days=None, now=now) == {'removed': 0, 'reclaimedBytes': 0}

    res = views.prune_stale(max_age_days=30, now=now)
    assert res['removed'] == 1
    assert res['reclaimedBytes'] > 0
    assert 'stale-dead' not in views.records
    assert 'stale-dead' not in views.saved
    assert 'stale-dead' not in views.saved_raw_digest
    assert ('stale-dead', 1) not in svc._client_snapshots

    remaining_db = {r[0] for r in db.execute('SELECT id FROM client_views').fetchall()}
    assert remaining_db == {
        'stale-connected', 'stale-dirty', 'stale-qattach',
        'stale-no-ts', 'stale-custodian', 'fresh-resumer',
    }


def _write_revision_file(rev_dir: Path, op_id: str, phase: str, *, payload_size: int = 8000, mtime: float) -> Path:
    rev_dir.mkdir(parents=True, exist_ok=True)
    p = rev_dir / (hashlib.sha256(op_id.encode()).hexdigest() + '.json')
    p.write_text(json.dumps({
        'phase': phase,
        'operationId': op_id,
        'messageId': 'msg-1',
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
    # 4. Aged session with pending-history-edit.json -> untouched.
    s_pend = home / 'sessions' / 'sess-pending'
    f_pend = _write_revision_file(s_pend / 'history-revisions', 'op-pend', 'committed', mtime=old_ts)
    (s_pend / 'pending-history-edit.json').write_text('{"operationId":"op-pend"}', encoding='utf-8')
    # 5. Aged active session -> untouched.
    s_act = home / 'sessions' / 'sess-active'
    f_act = _write_revision_file(s_act / 'history-revisions', 'op-act', 'committed', mtime=old_ts)
    # 6. Aged working-edit session -> untouched.
    s_work = home / 'sessions' / 'sess-working'
    f_work = _write_revision_file(s_work / 'history-revisions', 'op-work', 'committed', mtime=old_ts)
    # 7. Symlinked file -> untouched.
    outside = tmp_path / 'outside.json'
    outside.write_text(json.dumps({'phase': 'committed', 'pad': 'Z' * 8000}), encoding='utf-8')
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
    # Tombstone keeps file existence (no-replay guard) and preserves original mtime.
    assert f_ok.exists() and f_ok.stat().st_size < 300 and f_ok.stat().st_size < before_size
    assert abs(f_ok.stat().st_mtime - old_ts) < 0.01
    tomb = json.loads(f_ok.read_text(encoding='utf-8'))
    assert tomb['phase'] == 'committed' and tomb['operationId'] == 'op-ok' and tomb['bodyExpired'] is True

    # Protected files stay untouched.
    assert f_fresh.stat().st_size > 15_000
    assert f_prep.stat().st_size > 15_000
    assert f_pend.stat().st_size > 15_000
    assert f_act.stat().st_size > 15_000
    assert f_work.stat().st_size > 15_000
    assert outside.stat().st_size > 7000 and link_file.is_symlink()

    # Second pass skips already-compacted tombstone cleanly.
    res2 = app_housekeeping.compact_settled_history_revisions(
        home, {'sess-active'}, {'sess-working'}, max_age_days=7, now=now,
    )
    assert res2 == {'removed': 0, 'reclaimedBytes': 0, 'moreWork': False}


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

    # Both fresh and legacy saved policies inherit 7d / 30d defaults automatically.
    assert storage_cleanup.policy(app)['historyRevisionKeepDays'] == 7
    assert storage_cleanup.policy(app)['clientViewKeepDays'] == 30
    storage_cleanup.store(app, storage_cleanup.POLICY, {
        'revision': 2, 'enabled': True, 'keepDays': 7, 'maxUnusedBytes': 10 * 1024**3,
    })
    assert storage_cleanup.policy(app)['historyRevisionKeepDays'] == 7
    assert storage_cleanup.policy(app)['clientViewKeepDays'] == 30

    # Save custom values and verify applyPreset + omitted fields preserve them.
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
