"""Tests for disposable app housekeeping, retention livelock fixes, and delete cascades."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from amplifier_web import app_housekeeping as hk
from amplifier_web import application_retention as applications
from amplifier_web import consumer_bundles
from amplifier_web import managed_deletion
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


async def test_effective_config_bundled_sources_do_not_pin_obsolete_generation(app_manager):  # noqa: F811
    """Auto-resolved bundled runtime/sources paths in effective-configuration.json must not pin old gens."""
    manager, _, _ = app_manager
    folder = packaged(manager, 'a')
    session = manager.home / 'sessions' / 'idle-chat'
    session.mkdir(parents=True)
    (session / 'effective-configuration.json').write_text(json.dumps({
        'hooks': [{'module': 'hooks-routing', 'source': str(folder / 'payload/runtime/sources/abc123')}]
    }))
    result = await applications.reclaim(manager)
    assert result == {'removed': 1, 'retained': 0}
    assert not (folder / 'payload').exists()


def test_validate_bundle_verify_digests_false_checks_inventory_without_reading_file_bytes(tmp_path, monkeypatch):
    folder = tmp_path / 'payload'
    python = folder / 'python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'owned fixture interpreter')
    python.chmod(0o755)
    manifest = {
        'schema_version': 1,
        'product': 'amplifier-unified',
        'version': '99.0.0',
        'source': 'a' * 40,
        'target': 'linux-aarch64',
        'python': 'python/bin/python3.13',
        'files': [{
            'path': 'python/bin/python3.13',
            'sha256': hashlib.sha256(python.read_bytes()).hexdigest(),
            'size': python.stat().st_size,
            'mode': 0o755,
        }],
    }
    raw = json.dumps(manifest).encode()
    (folder / 'bundle.json').write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()

    monkeypatch.setattr(consumer_bundles, '_digest', lambda *a, **k: pytest.fail('Must not hash payload bytes'))
    checked = consumer_bundles.validate_bundle(folder, expected_sha256=sha, target='linux-aarch64', verify_digests=False)
    assert checked['version'] == '99.0.0'

    # Still rejects modified file size and extra files.
    python.write_bytes(b'short')
    with pytest.raises(ValueError, match='differs'):
        consumer_bundles.validate_bundle(folder, expected_sha256=sha, target='linux-aarch64', verify_digests=False)


async def test_retire_storage_drains_multiple_batches_and_runs_housekeeping(app_manager, monkeypatch):  # noqa: F811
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
        return {'status': 'completed', 'removedFileBytes': 0}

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


def test_prune_failed_releases_respects_age_validation_protection_and_processes(tmp_path):
    releases = tmp_path / 'updates/releases'
    releases.mkdir(parents=True)

    old_failed = releases / ('a' * 32)
    old_failed.mkdir()
    (old_failed / 'partial.tmp').write_bytes(b'x' * 100)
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


def test_prune_runtime_orphans_removes_stale_locks_and_empty_dirs(tmp_path):
    rt = tmp_path / 'runtime'
    rt.mkdir()
    stale_lock = rt / f".q-{'a' * 32}.lock"
    stale_lock.write_text('')

    live_dir = rt / ('b' * 16)
    live_dir.mkdir()
    (live_dir / '.venv').mkdir()
    live_lock = rt / f".{'b' * 16}.lock"
    live_lock.write_text('')

    held_lock = rt / f".{'c' * 16}.lock"
    held_lock.write_text('')

    empty_dir = rt / ('d' * 16)
    empty_dir.mkdir()
    _age(empty_dir, 48 * 3600)

    fd = os.open(held_lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        res = hk.prune_runtime_orphans(tmp_path, set())
    finally:
        os.close(fd)

    assert res['removed'] == 2
    assert not stale_lock.exists()
    assert live_lock.exists()
    assert held_lock.exists()
    assert not empty_dir.exists()
    assert live_dir.exists()


def test_prune_source_store_atomic_and_respects_external_override(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    store = home / 'source-store'
    (store / 'builds').mkdir(parents=True)
    (store / 'objects').mkdir(parents=True)
    (home / 'updates').mkdir(parents=True)

    old_build = store / 'builds' / 'old-build'
    old_build.mkdir()
    (old_build / 'wheel.whl').write_bytes(b'w' * 200)
    _age(old_build, 10 * 86400)

    fresh_build = store / 'builds' / 'fresh-build'
    fresh_build.mkdir()

    old_obj = store / 'objects' / 'dead-obj'
    old_obj.mkdir()
    (old_obj / 'file.py').write_bytes(b'x' * 300)
    _age(old_obj, 20 * 86400)

    ref_obj = store / 'objects' / 'live-obj'
    ref_obj.mkdir()
    _age(ref_obj, 20 * 86400)
    (home / 'updates/active.json').write_text(json.dumps({'path': str(ref_obj)}))

    # External override outside home must NEVER be touched.
    ext = tmp_path / 'external-store'
    (ext / 'builds/ext-old').mkdir(parents=True)
    _age(ext / 'builds/ext-old', 30 * 86400)
    monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', str(ext))
    assert hk.prune_source_store(home)['removed'] == 0
    assert (ext / 'builds/ext-old').exists()

    monkeypatch.delenv('AMPLIFIER_SOURCE_STORE', raising=False)
    res = hk.prune_source_store(home)
    assert res['removed'] == 2
    assert res['reclaimedBytes'] >= 500
    assert not old_build.exists()
    assert fresh_build.exists()
    assert not old_obj.exists()
    assert ref_obj.exists()


def test_prune_runtime_reports_logs_backups_and_ghost_projects(tmp_path):
    home = tmp_path / 'home'
    shared = tmp_path / 'shared'

    # Runtime reports
    dead_rep = home / 'runtime-reports' / 'dead-session'
    dead_rep.mkdir(parents=True)
    (dead_rep / 'mounted.json').write_bytes(b'r' * 128)
    _age(dead_rep, 48 * 3600)

    live_rep = home / 'runtime-reports' / 'live-session'
    live_rep.mkdir(parents=True)
    (live_rep / 'provider-choices.json').write_text('{}')
    old_plan = live_rep / 'live-mount-plan.json'
    old_plan.write_bytes(b'p' * 2048)
    _age(old_plan, 10 * 86400)

    rep_res = hk.prune_runtime_reports(home, {'live-session'})
    assert rep_res['removed'] == 2
    assert not dead_rep.exists()
    assert not old_plan.exists()
    assert (live_rep / 'provider-choices.json').exists()

    # Logs
    logs = home / 'logs'
    (logs / 'workers').mkdir(parents=True)
    launchd = logs / 'launchd.out.log'
    launchd.write_bytes(b'L' * (11 * 1024 * 1024))
    for i in range(55):
        p = logs / 'workers' / f'startup-{i:03d}.log'
        p.write_text('log')
        _age(p, (60 - i) * 10)
    log_res = hk.rotate_logs(home)
    assert log_res['removed'] == 6
    assert launchd.stat().st_size == 0
    assert (logs / 'launchd.out.log.1').stat().st_size == 1024 * 1024
    assert len(list((logs / 'workers').glob('startup-*.log'))) == 50

    # Stale backups
    sdir = shared / 'projects' / 'proj-a' / 'sessions' / 'sess-1'
    sdir.mkdir(parents=True)
    (sdir / 'metadata.json').write_text('{"ok": true}')
    meta_bak = sdir / 'metadata.json.backup'
    meta_bak.write_text('{"old": true}')
    _age(meta_bak, 10 * 86400)

    (sdir / 'transcript.jsonl').write_text('not-valid-json')
    tx_bak = sdir / 'transcript.jsonl.backup'
    tx_bak.write_text('{"role": "user"}\n')
    _age(tx_bak, 10 * 86400)

    bak_res = hk.prune_stale_backups(shared)
    assert bak_res['removed'] == 1
    assert not meta_bak.exists()
    assert tx_bak.exists()  # Primary was invalid JSON, so backup preserved!

    # Ghost qualification projects + catalog
    ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'f' * 32}-qualification-workspace"
    (ghost / 'sessions/s1').mkdir(parents=True)
    real_ghost = shared / 'projects' / f"-home-u-.amplifier-unified-updates-releases-{'e' * 32}-qualification-workspace"
    (real_ghost / 'sessions/s1').mkdir(parents=True)
    (real_ghost / 'sessions/s1/transcript.jsonl').write_text('{"role":"user"}\n')

    catalog = home / 'native-catalog.sqlite3'
    with sqlite3.connect(catalog) as db:
        db.execute('CREATE TABLE native_projects(namespace TEXT, project TEXT, value TEXT)')
        db.execute('CREATE TABLE native_rows(namespace TEXT, project TEXT, identity TEXT, value TEXT)')
        db.execute('INSERT INTO native_projects VALUES(?,?,?)', ('ns', ghost.name, '{}'))
        db.execute('INSERT INTO native_projects VALUES(?,?,?)', ('ns', 'normal-proj', '{}'))

    ghost_res = hk.prune_ghost_qualification_projects(home, shared)
    assert ghost_res['removed'] == 2
    assert not ghost.exists()
    assert real_ghost.exists()
    with sqlite3.connect(catalog) as db:
        remaining = [r[0] for r in db.execute('SELECT project FROM native_projects').fetchall()]
    assert remaining == ['normal-proj']


def test_diagnostics_enables_incremental_auto_vacuum_for_new_db(tmp_path):
    from amplifier_web.diagnostics import Diagnostics

    service = SimpleNamespace(data_dir=tmp_path, state={})
    Diagnostics(service)
    with sqlite3.connect(tmp_path / 'diagnostics/events.sqlite3') as db:
        assert db.execute('PRAGMA auto_vacuum').fetchone()[0] == 2
    assert hk.maintain_sqlite(tmp_path) == 1


def test_managed_deletion_cascade_cleans_reports_owned_resources_and_aux_tables(tmp_path):
    sid = '11111111-1111-1111-1111-111111111111'
    rep = tmp_path / 'runtime-reports' / sid
    rep.mkdir(parents=True)
    (rep / 'mounted.json').write_text('{}')

    owned = tmp_path / 'workspace-resources' / 'owned' / hashlib.sha256(sid.encode()).hexdigest()
    owned.mkdir(parents=True)
    (owned / 'state.json').write_text('{}')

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
    db.execute("INSERT INTO new_chat_handoffs VALUES('h1','o',?,'delivered',1.0,'{}')", (sid,))
    db.execute("INSERT INTO new_chat_handoffs VALUES('h2','o',?,'pending',1.0,'{}')", (sid,))

    plan = {'ids': [sid], 'nativeIds': [sid], 'rows': [], 'resourceIds': [], 'artifactIds': [], 'paths': [], 'workspace': str(tmp_path)}
    managed_deletion._cleanup_db(db, plan)
    managed_deletion._cleanup_session_dirs(tmp_path, plan)

    assert not rep.exists()
    assert not owned.exists()
    assert db.execute('SELECT count(*) FROM managed_deletions').fetchone()[0] == 1
    assert db.execute('SELECT count(*) FROM suggestion_cache').fetchone()[0] == 0
    assert db.execute('SELECT count(*) FROM automatic_naming_attempts').fetchone()[0] == 0
    assert [r[0] for r in db.execute('SELECT id FROM new_chat_handoffs').fetchall()] == ['h2']
