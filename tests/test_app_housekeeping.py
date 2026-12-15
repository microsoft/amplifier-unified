"""Tests for fail-closed app housekeeping, retention livelock fixes, contained symlinks,
CI event payload capping, and delete cascades."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

from amplifier_web import app_housekeeping as hk
from amplifier_web import application_retention as applications
from amplifier_web import managed_deletion
from amplifier_web import session_files
from amplifier_web import update_retention as retention
from tests.test_application_retention import app_manager, packaged  # noqa: F401


def _age(path: Path, seconds: float) -> None:
    ts = time.time() - seconds
    os.utime(path, (ts, ts))


async def test_unrelated_chat_write_during_payload_inspection_does_not_livelock_reclaim(app_manager, monkeypatch):  # noqa: F811
    """Unrelated session control-state writes must refresh snapshot once instead of aborting."""
    manager, _, calls = app_manager
    folder = packaged(manager, 'a')
    unrelated = manager.home / 'sessions' / 'unrelated-chat'
    unrelated.mkdir(parents=True)
    (unrelated / 'control-state.json').write_text(json.dumps({'version': 1}))

    original = retention._probe

    async def touch_unrelated(action, value, **kwargs):
        result = await original(action, value, **kwargs)
        if action == 'application-payload':
            (unrelated / 'control-state.json').write_text(json.dumps({'version': 1, 'touched': True}))
        return result

    monkeypatch.setattr(retention, '_probe', touch_unrelated)
    result = await applications.reclaim(manager)
    assert result == {'removed': 1, 'retained': 0}
    assert not (folder / 'payload').exists()
    assert calls.count('application-references') == 2


async def test_same_size_one_byte_modification_still_retains_application_payload(app_manager):  # noqa: F811
    """Full digest verification must still catch same-size in-place edits."""
    manager, _, _ = app_manager
    folder = packaged(manager, 'a')
    target = folder / 'payload/python/bin/python3.13'
    original = target.read_bytes()
    mutated = bytes([original[0] ^ 0x01]) + original[1:]
    assert len(mutated) == len(original)
    target.write_bytes(mutated)
    result = await applications.reclaim(manager)
    assert result == {'removed': 0, 'retained': 1}
    assert (folder / 'payload').exists()


async def test_retire_storage_drains_multiple_batches(app_manager, monkeypatch):  # noqa: F811
    from amplifier_web import updates, storage_cleanup, update_storage

    manager, _, _ = app_manager
    manager.service.data_dir = manager.home
    for letter in '123456':
        packaged(manager, letter)

    async def no_sleep(_):
        pass

    async def no_keys(_):
        pass

    async def no_cleanup(*args, **kwargs):
        return {'status': 'disabled', 'removedFileBytes': 0}

    published = []

    async def publish(**kwargs):
        published.append(kwargs)

    monkeypatch.setattr(updates.asyncio, 'sleep', no_sleep)
    monkeypatch.setattr(update_storage, 'scrub_stage_keys', no_keys)
    monkeypatch.setattr(storage_cleanup, 'run', no_cleanup)
    manager.publish = publish

    await updates.UpdateManager.retire_storage(manager)
    for letter in '123456':
        gen_dir = manager.home / 'updates/applications' / (letter * 40) / (letter * 32)
        assert not (gen_dir / 'payload').exists()
    assert published


def test_prune_failed_releases_fails_closed_and_unseals_readonly_files(tmp_path):
    releases = tmp_path / 'updates/releases'
    releases.mkdir(parents=True)

    old_failed = releases / ('a' * 32)
    old_failed.mkdir()
    sealed = old_failed / 'sealed'
    sealed.mkdir()
    (sealed / 'partial.tmp').write_bytes(b'x' * 100)
    (sealed / 'partial.tmp').chmod(0o444)
    sealed.chmod(0o555)
    _age(old_failed, 48 * 3600)

    recent_failed = releases / ('b' * 32)
    recent_failed.mkdir()

    validated = releases / ('c' * 32)
    validated.mkdir()
    (validated / 'validated.json').write_text('{}')
    _age(validated, 48 * 3600)

    protected = releases / ('d' * 32)
    protected.mkdir()
    _age(protected, 48 * 3600)

    in_use = releases / ('e' * 32)
    in_use.mkdir()
    _age(in_use, 48 * 3600)

    # Fails closed when protection evidence is None.
    assert hk.prune_failed_releases(tmp_path, None, process_text='')['removed'] == 0
    assert hk.prune_failed_releases(tmp_path, set(), process_text=None)['removed'] == 0
    assert old_failed.exists()

    res = hk.prune_failed_releases(
        tmp_path, {'d' * 32}, process_text=f'python {in_use}/venv'
    )
    assert res['removed'] == 1
    assert res['reclaimedBytes'] >= 100
    assert not old_failed.exists()
    assert recent_failed.exists()
    assert validated.exists()
    assert protected.exists()
    assert in_use.exists()


def test_prune_retired_shells_trims_old_manifests_and_empty_downloads(tmp_path):
    retired_gen = tmp_path / 'updates/applications' / ('a' * 40) / ('a' * 32)
    retired_gen.mkdir(parents=True)
    (retired_gen / 'validated.json').write_text('{}')
    manifest = retired_gen / 'bundle.manifest.json'
    manifest.write_bytes(b'm' * 4096)
    _age(manifest, 10 * 86400)

    active_gen = tmp_path / 'updates/applications' / ('b' * 40) / ('b' * 32)
    active_gen.mkdir(parents=True)
    active_manifest = active_gen / 'bundle.manifest.json'
    active_manifest.write_bytes(b'm' * 4096)
    _age(active_manifest, 10 * 86400)

    empty_dl = tmp_path / 'updates/consumer-downloads' / ('c' * 32)
    empty_dl.mkdir(parents=True)
    (empty_dl / 'selection.json').write_text('{}')
    _age(empty_dl, 10 * 86400)

    live_dl = tmp_path / 'updates/consumer-downloads' / ('d' * 32)
    live_dl.mkdir(parents=True)
    (live_dl / 'selection.json').write_text('{}')
    (live_dl / 'runtime.zip').write_bytes(b'zip')
    _age(live_dl, 10 * 86400)

    res = hk.prune_retired_shells(tmp_path, active_generation='b' * 32)
    assert res['removed'] == 2
    assert not manifest.exists()
    assert (retired_gen / 'validated.json').exists()
    assert active_manifest.exists()
    assert not empty_dl.exists()
    assert live_dl.exists()


def test_prune_runtime_orphans_requires_age_and_removes_only_genuinely_empty_dirs(tmp_path):
    rt = tmp_path / 'runtime'
    rt.mkdir()
    stale_lock = rt / f".q-{'a' * 32}.lock"
    stale_lock.write_text('')
    _age(stale_lock, 48 * 3600)

    fresh_lock = rt / f".q-{'e' * 32}.lock"
    fresh_lock.write_text('')

    live_dir = rt / ('b' * 16)
    live_dir.mkdir()
    (live_dir / '.venv').mkdir()
    live_lock = rt / f".{'b' * 16}.lock"
    live_lock.write_text('')
    _age(live_lock, 48 * 3600)

    held_lock = rt / f".{'c' * 16}.lock"
    held_lock.write_text('')
    _age(held_lock, 48 * 3600)

    empty_dir = rt / ('d' * 16)
    empty_dir.mkdir()
    _age(empty_dir, 48 * 3600)

    nonempty_no_venv = rt / ('f' * 16)
    nonempty_no_venv.mkdir()
    (nonempty_no_venv / 'pyproject.toml').write_text('[project]\n')
    _age(nonempty_no_venv, 48 * 3600)

    # Fails closed when referenced_projects is None.
    assert hk.prune_runtime_orphans(tmp_path, None)['removed'] == 0

    fd = os.open(held_lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = hk.prune_runtime_orphans(tmp_path, set())
    finally:
        os.close(fd)

    assert res['removed'] == 2
    assert not stale_lock.exists()
    assert fresh_lock.exists()
    assert live_lock.exists()
    assert held_lock.exists()
    assert not empty_dir.exists()
    assert nonempty_no_venv.exists()
    assert live_dir.exists()


async def test_unreadable_active_generation_fails_closed_for_retired_shells(tmp_path, monkeypatch):
    """Corrupt/unreadable active-generation receipt must skip retired-shell deletion."""
    from amplifier_web import application_generations as generations

    retired_gen = tmp_path / 'updates/applications' / ('a' * 40) / ('a' * 32)
    retired_gen.mkdir(parents=True)
    (retired_gen / 'validated.json').write_text('{}')
    manifest = retired_gen / 'bundle.manifest.json'
    manifest.write_bytes(b'm' * 4096)
    _age(manifest, 10 * 86400)

    assert hk.prune_retired_shells(tmp_path, hk.ACTIVE_GENERATION_UNKNOWN)['removed'] == 0
    assert manifest.exists()

    def broken(_home):
        raise ValueError('corrupt active pointer')

    monkeypatch.setattr(generations, 'active', broken)
    app = SimpleNamespace(data_dir=tmp_path, state={'sessions': []}, update_manager=None)
    res = await hk.run(app, budget_seconds=2.0)
    assert res['categories']['retiredShells']['removed'] == 0
    assert manifest.exists()


def test_runtime_reports_preserves_dormant_sessions_and_logs_refuse_symlinks(tmp_path):
    home = tmp_path / 'home'
    shared = tmp_path / 'shared'
    home.mkdir()

    # Populate durable dormant session in app.sqlite3 and native-catalog.sqlite3
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.execute("CREATE TABLE state_records(kind TEXT, id TEXT, value TEXT)")
        db.execute("INSERT INTO state_records VALUES('session', 'dormant-app', '{\"runtimeSessionId\":\"dormant-rt\"}')")
    with sqlite3.connect(home / 'native-catalog.sqlite3') as db:
        db.execute("CREATE TABLE native_rows(identity TEXT, public_id TEXT)")
        db.execute("INSERT INTO native_rows VALUES('dormant-native', 'pub-1')")

    known = hk._all_known_session_ids(home, {'live-session'})
    assert known == {'live-session', 'dormant-app', 'dormant-rt', 'dormant-native', 'pub-1'}

    dead_rep = home / 'runtime-reports' / 'deleted-session'
    dead_rep.mkdir(parents=True)
    (dead_rep / 'mounted.json').write_bytes(b'r' * 128)
    _age(dead_rep, 10 * 86400)

    dormant_rep = home / 'runtime-reports' / 'dormant-rt'
    dormant_rep.mkdir(parents=True)
    (dormant_rep / 'provider-choices.json').write_text('{}')
    old_plan = dormant_rep / 'live-mount-plan.json'
    old_plan.write_bytes(b'p' * 2048)
    _age(old_plan, 10 * 86400)
    _age(dormant_rep, 10 * 86400)

    rep_res = hk.prune_runtime_reports(home, known)
    assert rep_res['removed'] == 2
    assert not dead_rep.exists()
    assert not old_plan.exists()
    assert (dormant_rep / 'provider-choices.json').exists()

    # Logs: refuses symlink backup target
    logs = home / 'logs'
    (logs / 'workers').mkdir(parents=True)
    outside = tmp_path / 'outside-secret.txt'
    outside.write_text('do-not-overwrite')
    (logs / 'launchd.err.log.1').symlink_to(outside)
    err_log = logs / 'launchd.err.log'
    err_log.write_bytes(b'E' * (11 * 1024 * 1024))

    out_log = logs / 'launchd.out.log'
    out_log.write_bytes(b'L' * (11 * 1024 * 1024))
    for i in range(55):
        p = logs / 'workers' / f'startup-{i:03d}.log'
        p.write_text('log')
        _age(p, (60 - i) * 10)

    log_res = hk.rotate_logs(home)
    assert log_res['removed'] == 6  # 1 out_log + 5 worker logs; err_log skipped due to symlinked .1
    assert out_log.stat().st_size == 0
    assert (logs / 'launchd.out.log.1').stat().st_size == 1024 * 1024
    assert outside.read_text() == 'do-not-overwrite'
    assert err_log.stat().st_size == 11 * 1024 * 1024
    assert len(list((logs / 'workers').glob('startup-*.log'))) == 50

    # Ghost qualification projects: strictly empty + aged + unprotected only
    empty_ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'f' * 32}-qualification-workspace"
    (empty_ghost / 'sessions/s1').mkdir(parents=True)
    _age(empty_ghost, 48 * 3600)

    fresh_ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'d' * 32}-qualification-workspace"
    (fresh_ghost / 'sessions/s1').mkdir(parents=True)

    nonempty_ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'e' * 32}-qualification-workspace"
    (nonempty_ghost / 'sessions/s1').mkdir(parents=True)
    (nonempty_ghost / 'sessions/s1/metadata.json').write_text('{}')
    _age(nonempty_ghost, 48 * 3600)

    protected_ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'a' * 32}-qualification-workspace"
    (protected_ghost / 'sessions/s1').mkdir(parents=True)
    _age(protected_ghost, 48 * 3600)

    with sqlite3.connect(home / 'native-catalog.sqlite3') as db:
        db.execute('CREATE TABLE native_projects(namespace TEXT, project TEXT, value TEXT)')
        db.execute('DELETE FROM native_rows')
        db.execute('ALTER TABLE native_rows ADD COLUMN namespace TEXT')
        db.execute('ALTER TABLE native_rows ADD COLUMN project TEXT')
        db.execute('INSERT INTO native_projects VALUES(?,?,?)', ('ns', empty_ghost.name, '{}'))
        db.execute('INSERT INTO native_projects VALUES(?,?,?)', ('ns', 'normal-proj', '{}'))

    assert hk.prune_ghost_qualification_projects(home, shared, protected_releases=None)['removed'] == 0
    ghost_res = hk.prune_ghost_qualification_projects(home, shared, protected_releases={'a' * 32})
    assert ghost_res['removed'] == 2
    assert not empty_ghost.exists()
    assert fresh_ghost.exists()
    assert nonempty_ghost.exists()
    assert protected_ghost.exists()
    with sqlite3.connect(home / 'native-catalog.sqlite3') as db:
        remaining = [r[0] for r in db.execute('SELECT project FROM native_projects').fetchall()]
    assert remaining == ['normal-proj']


def test_diagnostics_enables_incremental_auto_vacuum_for_new_db(tmp_path):
    from amplifier_web.diagnostics import Diagnostics

    service = SimpleNamespace(data_dir=tmp_path, state={})
    Diagnostics(service)
    with sqlite3.connect(tmp_path / 'diagnostics/events.sqlite3') as db:
        assert db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
    assert hk.maintain_sqlite(tmp_path) == 1


def test_managed_deletion_contained_symlinks_and_safe_cascade(tmp_path):
    root = tmp_path / 'chat'
    (root / 'node_modules/pkg/bin').mkdir(parents=True)
    (root / 'node_modules/.bin').mkdir(parents=True)
    (root / 'node_modules/pkg/bin/cli.js').write_text('#!/usr/bin/env node\n')
    (root / 'node_modules/.bin/cli').symlink_to('../pkg/bin/cli.js')
    (root / '.venv/bin').mkdir(parents=True)
    (root / '.venv/pyvenv.cfg').write_text('home = /usr/bin\n')
    (root / '.venv/bin/python3').symlink_to(sys.executable)
    (root / '.venv/lib').mkdir()
    (root / '.venv/lib64').symlink_to('lib')

    inv = managed_deletion._inventory(root)
    assert inv is not None and inv['fileCount'] == 2

    outside = tmp_path / 'outside'
    outside.mkdir()
    (root / 'escape').symlink_to(outside)
    with pytest.raises(ValueError, match='symbolic link'):
        managed_deletion._inventory(root)

    # Cascade cleans runtime-reports and aux tables but leaves workspace-resources/owned untouched
    sid = '11111111-1111-1111-1111-111111111111'
    rep = tmp_path / 'runtime-reports' / sid
    rep.mkdir(parents=True)
    (rep / 'mounted.json').write_text('{}')

    db = sqlite3.connect(':memory:')
    db.executescript('''
        CREATE TABLE state_resources(id TEXT PRIMARY KEY);
        CREATE TABLE commands(id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT);
        CREATE TABLE managed_deletions(id TEXT PRIMARY KEY, token TEXT, phase TEXT, value TEXT);
        CREATE TABLE suggestion_cache(session_id TEXT PRIMARY KEY, source_key TEXT, suggestion TEXT, updated_at REAL);
        CREATE TABLE automatic_naming_attempts(id TEXT PRIMARY KEY, source TEXT);
        CREATE TABLE new_chat_handoffs(id TEXT PRIMARY KEY, owner TEXT, source TEXT, status TEXT, updated REAL, value TEXT);
    ''')
    db.execute('INSERT INTO managed_deletions VALUES(?,?,?,?)', (sid, 'tok', 'done', '{}'))
    db.execute('INSERT INTO suggestion_cache VALUES(?,?,?,?)', (sid, 'k', 's', 1.0))
    db.execute('INSERT INTO automatic_naming_attempts VALUES(?,?)', (sid, 'auto'))
    db.execute("INSERT INTO new_chat_handoffs VALUES('h1','o',?,'cancelled',1.0,'{}')", (sid,))
    db.execute("INSERT INTO new_chat_handoffs VALUES('h2','o','other-session','pending',1.0,'{}')")

    plan = {'ids': [sid], 'nativeIds': [sid], 'rows': [], 'resourceIds': [], 'artifactIds': [], 'paths': [], 'workspace': str(tmp_path)}
    managed_deletion._cleanup_db(db, plan)
    managed_deletion._cleanup_session_dirs(tmp_path, plan)

    assert not rep.exists()
    assert db.execute('SELECT count(*) FROM managed_deletions').fetchone()[0] == 1
    assert db.execute('SELECT count(*) FROM suggestion_cache').fetchone()[0] == 0
    assert db.execute('SELECT count(*) FROM automatic_naming_attempts').fetchone()[0] == 0
    assert [r[0] for r in db.execute('SELECT id FROM new_chat_handoffs').fetchall()] == ['h2']


def test_append_event_preserves_full_payload_for_lossless_migration(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    big = 'A' * (300 * 1024)
    payload = {
        'event_id': 'evt-1',
        'timestamp': '2026-12-15T00:00:00Z',
        'tool_name': 'read_file',
        'output': big,
    }
    ref = session_files.append_event(tmp_path / 'ws', 'sess-1', 'tool:post', payload)
    loaded = session_files.read_event(ref)
    assert loaded['data']['event_id'] == 'evt-1'
    assert loaded['data']['output'] == big


def test_prune_legacy_runtime_content_removes_inactive_and_fails_closed(tmp_path):
    idle_content = tmp_path / 'sessions' / 'idle-session' / 'runtime-content' / ('a' * 64)
    idle_content.mkdir(parents=True)
    (idle_content / 'bundle.yaml').write_text('bundle: {name: old}\n')

    active_content = tmp_path / 'sessions' / 'active-session' / 'runtime-content' / ('b' * 64)
    active_content.mkdir(parents=True)
    (active_content / 'bundle.yaml').write_text('bundle: {name: live}\n')

    # Fail closed when active_session_ids or process_text is None.
    assert app_housekeeping.prune_legacy_runtime_content(tmp_path, None, process_text='') == {
        'removed': 0, 'reclaimedBytes': 0,
    }
    assert app_housekeeping.prune_legacy_runtime_content(tmp_path, set(), process_text=None) == {
        'removed': 0, 'reclaimedBytes': 0,
    }
    assert idle_content.exists() and active_content.exists()

    # Inactive session's dead runtime-content is removed; active session's is kept.
    result = app_housekeeping.prune_legacy_runtime_content(
        tmp_path, {'active-session'}, process_text='python3 runtime_worker.py',
    )
    assert result['removed'] == 1
    assert result['reclaimedBytes'] > 0
    assert not (tmp_path / 'sessions' / 'idle-session' / 'runtime-content').exists()
    assert active_content.exists()

