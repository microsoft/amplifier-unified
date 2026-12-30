"""Tests for warm HistoryDirectory snapshot pooling and PRAGMA temp_store=MEMORY."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import task_resources
from amplifier_web.client_observations import DirectoryFacts
from amplifier_web.diagnostics import Diagnostics
from amplifier_web.history_directory import _SNAPSHOT_POOL_MAX, HistoryDirectory
from amplifier_web.history_read_model import ModelStore
from amplifier_web.native_catalog import SCALAR_COLUMNS, NativeCatalog, row_scalars


def _insert_native_rows(catalog: NativeCatalog, workspace: Path, rows: list[dict], *, project: str = 'proj-1') -> None:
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


def _seed_directory(tmp_path: Path, *, with_native: bool = True, journal_mode: str = 'WAL', local_count: int = 1):
    data_dir = tmp_path / 'data'
    data_dir.mkdir(parents=True, exist_ok=True)
    ws = tmp_path / 'ws'
    db = sqlite3.connect(data_dir / 'app.sqlite3')
    db.execute(f'PRAGMA journal_mode={journal_mode}')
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
    rows = [
        {
            'id': f'local-{i}',
            'title': f'Local {i}',
            'workspace': str(ws),
            'workspaceId': 'ws-1',
            'sessionKind': 'root',
            'status': 'idle',
            'createdAt': 100.0 + i,
            'updatedAt': 100.0 + i,
            'recentActivityAt': 100.0 + i,
        }
        for i in range(1, local_count + 1)
    ]
    state['sessions'].extend(rows)
    directory.sync(rows, state)
    db.commit()
    catalog = None
    if with_native:
        catalog = NativeCatalog(data_dir / 'native-catalog.sqlite3', tmp_path / 'amp')
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-1', 'title': 'Native One'}])
        directory.bind(catalog)
    return service, directory, catalog, state, ws


def _open_etilqs_fds() -> list[str]:
    found = []
    for fd in os.listdir('/proc/self/fd'):
        try:
            target = os.readlink(f'/proc/self/fd/{fd}')
        except OSError:
            continue
        if os.path.basename(target).startswith('etilqs_'):
            found.append(target)
    return found


def test_read_snapshot_sets_temp_store_memory_and_enforces_ro(tmp_path: Path):
    service, directory, catalog, state, _ws = _seed_directory(tmp_path, with_native=True)
    try:
        reader = directory.read_snapshot(state)
        try:
            assert reader.db.execute('PRAGMA temp_store').fetchone()[0] == 2
            assert reader.db.in_transaction
            with pytest.raises(sqlite3.OperationalError) as local_err:
                reader.db.execute("DELETE FROM history_local_rows WHERE id='local-1'")
            assert local_err.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
            with pytest.raises(sqlite3.OperationalError) as native_err:
                reader.db.execute("DELETE FROM history_native.native_rows WHERE identity='nat-1'")
            assert native_err.value.sqlite_errorcode == sqlite3.SQLITE_READONLY
        finally:
            reader.close()
        # Durable data in both DBs remains intact.
        assert service.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
        assert catalog is not None
        with catalog.connect() as ndb:
            assert ndb.execute('SELECT COUNT(*) FROM native_rows').fetchone()[0] == 1
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_reuses_warm_connection_and_revokes_closed_lease(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        r1 = directory.read_snapshot(state)
        leaked_lease = r1.db
        raw_db1 = r1.db._active()
        r1.close()
        assert r1._closed is True

        # Second checkout gets a fresh wrapper around the same warm physical connection.
        r2 = directory.read_snapshot(state)
        try:
            assert r2 is not r1
            assert r1._closed is True
            assert r2.db._active() is raw_db1
            assert r2.db.in_transaction is True
            # Neither r1.db nor a previously captured lease reference may touch r2's connection.
            with pytest.raises(sqlite3.ProgrammingError):
                r1.db.execute('ROLLBACK')
            with pytest.raises(sqlite3.ProgrammingError):
                leaked_lease.execute('ROLLBACK')
            assert r2.db.in_transaction is True
        finally:
            r2.close()

        # Subsequent local update/insert/delete and native insert/delete are immediately visible.
        row2 = {
            'id': 'local-2',
            'title': 'Local Two',
            'workspace': str(ws),
            'workspaceId': 'ws-1',
            'sessionKind': 'root',
            'status': 'idle',
            'createdAt': 102.0,
            'updatedAt': 102.0,
            'recentActivityAt': 102.0,
        }
        state['sessions'].append(row2)
        directory.sync([row2], state)
        service.db.commit()
        assert catalog is not None
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-2', 'title': 'Native Two'}])

        r3 = directory.read_snapshot(state)
        try:
            assert r3.db._active() is raw_db1
            local_ids = {row[0] for row in r3.db.execute('SELECT id FROM history_local_rows')}
            native_ids = {row[0] for row in r3.db.execute('SELECT identity FROM history_native.native_rows')}
            assert local_ids == {'local-1', 'local-2'}
            assert native_ids == {'nat-1', 'nat-2'}
        finally:
            r3.close()
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_unfinished_cursors_and_exception_never_pin_wal_or_serve_stale(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True, local_count=3)
    assert catalog is not None
    _insert_native_rows(
        catalog,
        ws,
        [
            {'nativeIdentity': 'nat-2', 'title': 'Native Two'},
            {'nativeIdentity': 'nat-3', 'title': 'Native Three'},
        ],
    )
    try:
        # Case 1: Partially consumed cursors left open on BOTH main and history_native.
        r1 = directory.read_snapshot(state)
        raw_db1 = r1.db._active()
        local_cur = r1.db.execute('SELECT id FROM history_local_rows')
        native_cur = r1.db.execute('SELECT identity FROM history_native.native_rows')
        assert local_cur.fetchone() is not None
        assert native_cur.fetchone() is not None
        r1.close()

        # Both retained cursors must be closed and unusable after snapshot close.
        with pytest.raises(sqlite3.ProgrammingError):
            local_cur.fetchone()
        with pytest.raises(sqlite3.ProgrammingError):
            native_cur.fetchone()
        assert raw_db1.in_transaction is False

        # Commit a 4th row to both DBs and verify TRUNCATE checkpoints are NOT blocked.
        row4 = {
            'id': 'local-4',
            'title': 'Local 4',
            'workspace': str(ws),
            'workspaceId': 'ws-1',
            'sessionKind': 'root',
            'status': 'idle',
            'createdAt': 104.0,
            'updatedAt': 104.0,
            'recentActivityAt': 104.0,
        }
        state['sessions'].append(row4)
        directory.sync([row4], state)
        service.db.commit()
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-4', 'title': 'Native Four'}])

        assert service.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0
        with catalog.connect() as ndb:
            assert ndb.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0

        # Next pooled checkout reuses raw_db1 and sees all 4 rows in both DBs (no stale snapshot).
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is raw_db1
            assert r2.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 4
            assert r2.db.execute('SELECT COUNT(*) FROM history_native.native_rows').fetchone()[0] == 4
        finally:
            r2.close()

        # Case 2: Exception during cursor iteration keeps cursor alive in retained traceback
        # while finally: reader.close() runs (mirrors directory_state._metadata failure path).
        retained_exc = None
        r3 = directory.read_snapshot(state)
        raw_db3 = r3.db._active()
        try:
            try:
                rows = r3.db.execute('SELECT id FROM history_local_rows')
                for _row in rows:
                    raise RuntimeError('simulated decode failure')
            finally:
                r3.close()
        except RuntimeError as exc:
            retained_exc = exc
        assert retained_exc is not None
        # Closing during exception unwind discards and closes the connection rather than pooling.
        with pytest.raises(sqlite3.ProgrammingError):
            raw_db3.execute('SELECT 1')

        row5 = {**row4, 'id': 'local-5', 'title': 'Local 5'}
        state['sessions'].append(row5)
        directory.sync([row5], state)
        service.db.commit()
        assert service.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] == 0

        r4 = directory.read_snapshot(state)
        try:
            assert r4.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 5
        finally:
            r4.close()
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_resets_callbacks_udfs_and_connection_state(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(tmp_path, with_native=True)
    try:
        traced: list[str] = []
        progress_hits: list[int] = []
        r1 = directory.read_snapshot(state)
        raw_db1 = r1.db._active()
        r1.db.set_trace_callback(traced.append)
        r1.db.set_progress_handler(lambda: (progress_hits.append(1), 0)[1], 1)
        r1.db.row_factory = sqlite3.Row
        r1.db.text_factory = bytes
        r1.db.create_function('custom_tag', 0, lambda: 'stale')
        r1.db.execute('PRAGMA automatic_index=OFF')
        r1.db.execute('PRAGMA query_only=ON')
        assert r1.db.execute('SELECT custom_tag()').fetchone()[0] == b'stale'
        r1.close()

        traced_before = len(traced)
        progress_before = len(progress_hits)
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is raw_db1
            assert r2.db.row_factory is None
            assert r2.db.text_factory is str
            assert r2.db.execute('PRAGMA automatic_index').fetchone()[0] == 1
            assert r2.db.execute('PRAGMA query_only').fetchone()[0] == 0
            assert r2.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
            with pytest.raises(sqlite3.OperationalError):
                r2.db.execute('SELECT custom_tag()')
        finally:
            r2.close()
        assert len(traced) == traced_before
        assert len(progress_hits) == progress_before
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_pool_bounds_bind_invalidation_and_teardown(tmp_path: Path):
    service, directory, _catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        # 1. Idle pool size is strictly capped at _SNAPSHOT_POOL_MAX even after burst concurrency.
        readers = [directory.read_snapshot(state) for _ in range(_SNAPSHOT_POOL_MAX + 2)]
        raw_dbs = [r.db._active() for r in readers]
        assert len({id(db) for db in raw_dbs}) == _SNAPSHOT_POOL_MAX + 2
        for r in readers:
            r.close()
        assert len(directory._snapshot_pool) == _SNAPSHOT_POOL_MAX
        closed_count = 0
        for db in raw_dbs:
            try:
                db.execute('SELECT 1').fetchone()
            except sqlite3.ProgrammingError:
                closed_count += 1
        assert closed_count == 2

        # 2. A snapshot whose transaction was lost (rolled back mid-checkout) is discarded.
        broken = directory.read_snapshot(state)
        broken_db = broken.db._active()
        broken.db.execute('ROLLBACK')
        broken.close()
        with pytest.raises(sqlite3.ProgrammingError):
            broken_db.execute('SELECT 1')

        # 3. Late return of an in-flight reader after bind(catalog2) is discarded, not pooled.
        in_flight_old = directory.read_snapshot(state)
        in_flight_old_db = in_flight_old.db._active()
        old_pooled = [entry.db for entry in directory._snapshot_pool]
        assert old_pooled
        catalog2 = NativeCatalog(service.data_dir / 'native-catalog-2.sqlite3', tmp_path / 'amp2')
        _insert_native_rows(catalog2, ws, [{'nativeIdentity': 'cat2-only', 'title': 'Cat2'}], project='proj-2')
        directory.bind(catalog2)
        assert len(directory._snapshot_pool) == 0
        for db in old_pooled:
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute('SELECT 1')
        in_flight_old.close()
        assert len(directory._snapshot_pool) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            in_flight_old_db.execute('SELECT 1')

        r_cat2 = directory.read_snapshot(state)
        try:
            ids = {row[0] for row in r_cat2.db.execute('SELECT identity FROM history_native.native_rows')}
            assert ids == {'cat2-only'}
        finally:
            r_cat2.close()

        # 4. directory.close() drains pooled connections and rejects late returns.
        in_flight = directory.read_snapshot(state)
        in_flight_db = in_flight.db._active()
        warm = directory.read_snapshot(state)
        warm_db = warm.db._active()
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


@pytest.mark.parametrize('journal_mode', ['WAL', 'DELETE'])
def test_read_snapshot_relative_data_dir_and_journal_modes(tmp_path: Path, monkeypatch, journal_mode: str):
    service, directory, _catalog, state, _ws = _seed_directory(
        tmp_path, with_native=True, journal_mode=journal_mode,
    )
    monkeypatch.chdir(tmp_path)
    service.data_dir = Path('data')
    try:
        r1 = directory.read_snapshot(state)
        try:
            assert r1.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
            assert r1.db.execute('SELECT COUNT(*) FROM history_native.native_rows').fetchone()[0] == 1
        finally:
            r1.close()
        assert len(directory._snapshot_pool) == 1
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_discards_pool_when_app_db_replaced(tmp_path: Path):
    service, directory, _catalog, state, _ws = _seed_directory(
        tmp_path, with_native=False, journal_mode='DELETE',
    )
    try:
        r1 = directory.read_snapshot(state)
        db1 = r1.db._active()
        r1.close()
        assert len(directory._snapshot_pool) == 1

        # Keep an in-flight reader open across the file replacement as well.
        in_flight = directory.read_snapshot(state)
        in_flight_db = in_flight.db._active()

        app_path = service.data_dir / 'app.sqlite3'
        replacement = service.data_dir / 'app.sqlite3.new'
        with closing(sqlite3.connect(replacement)) as dst:
            service.db.backup(dst)
            dst.execute("UPDATE history_local_rows SET title = 'Replaced DB Title' WHERE id = 'local-1'")
            dst.commit()
        os.replace(replacement, app_path)

        # Late return of pre-replacement reader must be discarded, not pooled.
        in_flight.close()
        assert len(directory._snapshot_pool) == 0
        with pytest.raises(sqlite3.ProgrammingError):
            in_flight_db.execute('SELECT 1')

        # New checkout opens the replacement DB and reads the updated row.
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is not db1
            title = r2.db.execute("SELECT title FROM history_local_rows WHERE id = 'local-1'").fetchone()[0]
            assert title == 'Replaced DB Title'
        finally:
            r2.close()
    finally:
        directory.close()
        service.db.close()


@pytest.mark.skipif(not Path('/proc/self/fd').exists(), reason='Requires /proc/self/fd to inspect unlinked SQLite temp files')
def test_read_snapshot_zero_etilqs_temp_files_on_large_sort(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        assert catalog is not None
        # Seed 3,000 native rows with padded descriptions to force a >3 MiB ORDER BY sort.
        pad = 'x' * 1024
        _insert_native_rows(
            catalog,
            ws,
            [
                {'nativeIdentity': f'nat-bulk-{i:04d}', 'title': f'Bulk {i}', 'description': pad, 'updatedAt': float(i)}
                for i in range(3000)
            ],
        )

        # Positive control: with PRAGMA temp_store=FILE, the same sorted query MUST open an etilqs FD.
        with closing(sqlite3.connect(service.data_dir / 'app.sqlite3')) as control_db:
            control_db.execute('PRAGMA temp_store=FILE')
            control_db.execute('ATTACH DATABASE ? AS history_native', (str(catalog.path),))
            control_dir = HistoryDirectory(service, db=control_db, snapshot=True)
            control_dir._native_path = str(catalog.path.resolve())
            control_dir._native_namespace = catalog.namespace
            control_dir._frozen_state = state
            sql, params = control_dir.effective(state)
            cur = control_db.execute(sql + ' SELECT * FROM directory_rows ORDER BY ordinal, id', params)
            try:
                assert cur.fetchone() is not None
                assert _open_etilqs_fds(), 'Positive control failed to trigger temp_store=FILE spill'
            finally:
                cur.close()

        # Under test: pooled read_snapshot (PRAGMA temp_store=MEMORY) opens ZERO etilqs FDs
        # while the sorted DirectoryFacts cursor is actively open.
        reader = directory.read_snapshot(state)
        try:
            owner = SimpleNamespace(row_facts=lambda row, read, pins: (row, row.get('workspace'), ()))
            facts = DirectoryFacts(owner, reader, reader._frozen_state)
            try:
                assert facts.has(0) is True
                assert _open_etilqs_fds() == []
            finally:
                facts.close()
        finally:
            reader.close()
    finally:
        directory.close()
        service.db.close()


def test_bonus_temp_store_memory_pragmas(tmp_path: Path):
    # 1. task_resources.connect preserves journal_mode=delete while enabling PRAGMA temp_store=MEMORY.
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
