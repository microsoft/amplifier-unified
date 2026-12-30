"""Tests for warm HistoryDirectory snapshot pooling and PRAGMA temp_store=MEMORY."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import effective_index, task_resources
from amplifier_web.client_observations import DirectoryFacts
from amplifier_web.diagnostics import Diagnostics
from amplifier_web.history_directory import _SNAPSHOT_POOL_MAX, HistoryDirectory
from amplifier_web.history_read_model import ModelStore
from amplifier_web.native_catalog import SCALAR_COLUMNS, NativeCatalog, row_scalars


def _insert_native_rows(catalog: NativeCatalog, workspace: Path, rows: list[dict]) -> None:
    project = 'proj-1'
    summary = {
        'id': 'ws-1',
        'nativeProject': project,
        'path': str(workspace),
        'name': workspace.name,
        'available': True,
    }
    cols = ','.join(('namespace', 'project', 'identity', 'value', *SCALAR_COLUMNS))
    placeholders = ','.join('?' for _ in range(4 + len(SCALAR_COLUMNS)))
    values = []
    for item in rows:
        identity = item['nativeIdentity']
        row = {
            'id': uuid.uuid5(uuid.NAMESPACE_URL, f'amplifier-session:{project}/{identity}').hex,
            'nativeProject': project,
            'workspaceId': 'ws-1',
            'workspace': str(workspace),
            'title': identity,
            'createdAt': 90.0,
            'updatedAt': 90.0,
            'sessionKind': 'root',
            'status': 'idle',
            **item,
        }
        values.append((catalog.namespace, project, identity, json.dumps(row), *row_scalars(row, summary)))
    with catalog.connect() as ndb:
        ndb.execute(
            'INSERT OR REPLACE INTO native_projects VALUES(?,?,?)',
            (catalog.namespace, project, json.dumps({'workspace': summary})),
        )
        ndb.executemany(f'INSERT OR REPLACE INTO native_rows ({cols}) VALUES({placeholders})', values)
        ndb.commit()


def _seed_directory(tmp_path: Path, *, with_native: bool = True):
    data_dir = tmp_path / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / 'ws'
    db = sqlite3.connect(data_dir / 'app.sqlite3')
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA temp_store=MEMORY')
    db.execute('CREATE TABLE IF NOT EXISTS managed_deletions(id TEXT PRIMARY KEY, phase TEXT, value TEXT)')
    state = {
        'sessions': [],
        'workspaces': [{'id': 'ws-1', 'path': str(ws), 'name': 'ws'}],
        'pinnedSessionIds': [],
        'hiddenNativeSessions': [],
        'hiddenNativeWorkspaces': [],
        'attentionRead': {},
    }
    service = SimpleNamespace(db=db, data_dir=data_dir, _state=state)
    directory = HistoryDirectory(service)
    row = {
        'id': 'local-1',
        'title': 'Local One',
        'workspace': str(ws),
        'workspaceId': 'ws-1',
        'sessionKind': 'root',
        'status': 'idle',
        'createdAt': 100.0,
        'updatedAt': 100.0,
        'recentActivityAt': 100.0,
    }
    state['sessions'].append(row)
    directory.sync([row], state)
    db.commit()
    catalog = None
    if with_native:
        catalog = NativeCatalog(data_dir / 'native-catalog.sqlite3', tmp_path / 'amp')
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-1', 'title': 'Native One'}])
        directory.bind(catalog)
    return service, directory, catalog, state, ws


def test_read_snapshot_sets_temp_store_memory_and_enforces_ro(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(tmp_path, with_native=True)
    try:
        reader = directory.read_snapshot(state)
        try:
            # PRAGMA temp_store == 2 means MEMORY.
            assert reader.db.execute('PRAGMA temp_store').fetchone()[0] == 2
            assert reader.db.in_transaction
            assert reader._allow_snapshot_temp is True
            # Main and attached native DBs must be OS/SQLite read-only.
            with pytest.raises(sqlite3.OperationalError):
                reader.db.execute("DELETE FROM history_local_rows WHERE id='local-1'")
            with pytest.raises(sqlite3.OperationalError):
                reader.db.execute("DELETE FROM history_native.native_rows WHERE identity='nat-1'")
            # Connection-local TEMP tables must still work inside the pinned snapshot.
            assert effective_index.ensure_fresh(reader) is True
            count = reader.db.execute('SELECT COUNT(*) FROM temp.effective_root_index').fetchone()[0]
            assert count == 2
        finally:
            reader.close()
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_reuses_warm_connection_and_effective_index(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        r1 = directory.read_snapshot(state)
        db1 = r1.db
        try:
            assert effective_index.ensure_fresh(r1) is True
            changes_after_build = r1.db.total_changes
            assert changes_after_build > 0
            fence1 = r1._effective_index_fence
        finally:
            r1.close()
        assert r1._closed is True

        # Second checkout must return a fresh wrapper around the same warm DB,
        # keep r1._closed == True, and hit the warm temp.effective_root_index with 0 DML.
        r2 = directory.read_snapshot(state)
        try:
            assert r2 is not r1
            assert r1._closed is True
            assert r2.db is db1
            assert effective_index.ensure_fresh(r2) is True
            assert r2._effective_index_fence == fence1
            assert r2.db.total_changes == changes_after_build
        finally:
            r2.close()

        # After a committed native write, the next pooled snapshot sees the new row immediately.
        assert catalog is not None
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-2', 'title': 'Native Two'}])
        r3 = directory.read_snapshot(state)
        try:
            assert r3.db is db1
            assert effective_index.ensure_fresh(r3) is True
            native_ids = {
                row[0] for row in r3.db.execute('SELECT COALESCE(native_id, id) FROM temp.effective_root_index')
            }
            assert native_ids == {'local-1', 'nat-1', 'nat-2'}
        finally:
            r3.close()
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_releases_wal_snapshot_and_clears_callbacks(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(tmp_path, with_native=True)
    try:
        traced: list[str] = []
        progress_hits: list[int] = []
        r1 = directory.read_snapshot(state)
        db1 = r1.db
        r1.db.set_trace_callback(traced.append)
        r1.db.set_progress_handler(lambda: (progress_hits.append(1), 0)[1], 1)
        assert effective_index.ensure_fresh(r1) is True
        r1.close()
        # Closing must commit temp-only state and release the WAL read mark.
        assert db1.in_transaction is False
        # WAL TRUNCATE checkpoint on main writer must not be blocked by the idle pooled conn.
        service.db.execute(
            'UPDATE history_directory_layout SET revision = revision + 1 WHERE version = 1'
        )
        service.db.commit()
        busy, _log, _ckpt = service.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
        assert busy == 0

        # Callbacks from r1 must never fire on r2.
        traced_before = len(traced)
        progress_before = len(progress_hits)
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db is db1
            r2.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()
        finally:
            r2.close()
        assert len(traced) == traced_before
        assert len(progress_hits) == progress_before
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_pool_bounds_invalidation_and_teardown(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(tmp_path, with_native=True)
    try:
        # 1. Pool size is strictly capped at _SNAPSHOT_POOL_MAX even after burst concurrency.
        readers = [directory.read_snapshot(state) for _ in range(_SNAPSHOT_POOL_MAX + 2)]
        dbs = [r.db for r in readers]
        assert len({id(db) for db in dbs}) == _SNAPSHOT_POOL_MAX + 2
        for r in readers:
            r.close()
        assert len(directory._snapshot_pool) == _SNAPSHOT_POOL_MAX
        # The excess connections that could not fit in the pool must have been closed.
        closed_count = 0
        for db in dbs:
            try:
                db.execute('SELECT 1').fetchone()
            except sqlite3.ProgrammingError:
                closed_count += 1
        assert closed_count == 2

        # 2. A snapshot whose transaction was lost (rolled back mid-query) is discarded, not pooled.
        broken = directory.read_snapshot(state)
        broken_db = broken.db
        broken_db.execute('ROLLBACK')
        broken.close()
        with pytest.raises(sqlite3.ProgrammingError):
            broken_db.execute('SELECT 1')

        # 3. bind() to a new catalog drains and closes previously pooled connections.
        old_dbs = [entry.db for entry in directory._snapshot_pool]
        assert old_dbs
        catalog2 = NativeCatalog(service.data_dir / 'native-catalog-2.sqlite3', tmp_path / 'amp2')
        directory.bind(catalog2)
        assert len(directory._snapshot_pool) == 0
        for db in old_dbs:
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')

        # 4. directory.close() closes pooled conns and rejects late returns from in-flight readers.
        in_flight = directory.read_snapshot(state)
        in_flight_db = in_flight.db
        warm = directory.read_snapshot(state)
        warm_db = warm.db
        warm.close()
        assert len(directory._snapshot_pool) == 1
        directory.close()
        assert len(directory._snapshot_pool) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            warm_db.execute('SELECT 1')
        in_flight.close()
        assert len(directory._snapshot_pool) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            in_flight_db.execute('SELECT 1')
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_discards_pool_when_app_db_replaced(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(tmp_path, with_native=False)
    try:
        r1 = directory.read_snapshot(state)
        db1 = r1.db
        r1.close()
        assert len(directory._snapshot_pool) == 1

        # Atomically replace app.sqlite3 with a new inode via backup + os.replace.
        app_path = service.data_dir / 'app.sqlite3'
        replacement = service.data_dir / 'app.sqlite3.new'
        with sqlite3.connect(replacement) as dst:
            service.db.backup(dst)
        os.replace(replacement, app_path)

        r2 = directory.read_snapshot(state)
        try:
            assert r2.db is not db1
            with pytest.raises(sqlite3.ProgrammingError):
                db1.execute('SELECT 1')
        finally:
            r2.close()
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_zero_temp_files_on_large_sort(tmp_path: Path, monkeypatch):
    sqlite_tmp = tmp_path / 'sqlite-tmp'
    sqlite_tmp.mkdir()
    monkeypatch.setenv('SQLITE_TMPDIR', str(sqlite_tmp))
    monkeypatch.setenv('TMPDIR', str(sqlite_tmp))

    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        assert catalog is not None
        # Seed 2,000 native rows with padded descriptions to force a multi-MB ORDER BY sort.
        pad = 'x' * 512
        _insert_native_rows(
            catalog,
            ws,
            [
                {'nativeIdentity': f'nat-bulk-{i:04d}', 'title': f'Bulk {i}', 'description': pad, 'updatedAt': float(i)}
                for i in range(2000)
            ],
        )

        reader = directory.read_snapshot(state)
        try:
            owner = SimpleNamespace(row_facts=lambda row, read, pins: (row, row.get('workspace'), ()))
            facts = DirectoryFacts(owner, reader, reader._frozen_state)
            try:
                assert facts.has(0) is True
            finally:
                facts.close()
        finally:
            reader.close()

        assert list(sqlite_tmp.glob('*etilqs*')) == []
    finally:
        directory.close()
        service.db.close()


def test_bonus_temp_store_memory_pragmas(tmp_path: Path):
    # 1. task_resources.connect keeps journal_mode=delete (required by ?mode=ro reads)
    #    while enabling PRAGMA temp_store=MEMORY.
    res_db = task_resources.connect(tmp_path)
    try:
        assert res_db.execute('PRAGMA temp_store').fetchone()[0] == 2
        assert res_db.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'delete'
    finally:
        res_db.close()

    # 2. Diagnostics._db enables PRAGMA temp_store=MEMORY.
    diag = Diagnostics(SimpleNamespace(data_dir=tmp_path, state={}, _deleted_session_ids=set()))
    with diag._db() as diag_db:
        assert diag_db.execute('PRAGMA temp_store').fetchone()[0] == 2

    # 3. history_read_model.ModelStore enables PRAGMA temp_store=MEMORY.
    store = ModelStore(tmp_path)
    try:
        assert store.db.execute('PRAGMA temp_store').fetchone()[0] == 2
    finally:
        store.close()
