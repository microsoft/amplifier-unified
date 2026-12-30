"""Tests for warm HistoryDirectory snapshot pooling and PRAGMA temp_store=MEMORY."""
from __future__ import annotations

import copy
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
            # Unsupported mutable/untracked sqlite3.Connection APIs are rejected by the lease allowlist.
            for forbidden in ('blobopen', 'set_authorizer', 'create_aggregate', 'create_collation', 'setlimit', 'executescript'):
                assert not hasattr(reader.db, forbidden)
        finally:
            reader.close()
        assert service.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
        assert catalog is not None
        with catalog.connect() as ndb:
            assert ndb.execute('SELECT COUNT(*) FROM native_rows').fetchone()[0] == 1
    finally:
        directory.close()
        service.db.close()


def test_read_snapshot_reuses_warm_connection_and_revokes_all_handles(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        r1 = directory.read_snapshot(state)
        leaked_lease = r1.db
        leaked_execute = r1.db.execute
        leaked_cursor = r1.db.execute('SELECT id FROM history_local_rows')
        leaked_iter = iter(leaked_cursor)
        raw_db1 = r1.db._active()
        assert leaked_cursor.connection is leaked_lease
        assert leaked_iter is leaked_cursor
        assert leaked_iter.connection is leaked_lease
        assert [row[0] for row in r1.db.execute('SELECT id FROM history_local_rows')] == ['local-1']
        # Neither the lease nor its cursor may be shallow- or deep-copied (matching sqlite3).
        for copy_fn in (copy.copy, copy.deepcopy):
            with pytest.raises(TypeError):
                copy_fn(r1.db)
            with pytest.raises(TypeError):
                copy_fn(leaked_cursor)
        r1.close()
        assert r1._closed is True

        # Second checkout reuses raw_db1 while EVERY handle from r1 is revoked.
        r2 = directory.read_snapshot(state)
        try:
            assert r2 is not r1
            assert r1._closed is True
            assert r2.db._active() is raw_db1
            assert r2.db.in_transaction is True
            for attack in (
                lambda: r1.db.execute('ROLLBACK'),
                lambda: leaked_lease.execute('ROLLBACK'),
                lambda: leaked_execute('ROLLBACK'),
                lambda: leaked_cursor.fetchone(),
                lambda: next(leaked_iter),
                lambda: leaked_cursor.connection.execute('ROLLBACK'),
                lambda: leaked_iter.execute('ROLLBACK'),
            ):
                with pytest.raises(sqlite3.ProgrammingError):
                    attack()
            assert r2.db.in_transaction is True
        finally:
            r2.close()

        # Verify local insert, update, delete and native insert, delete are visible on reuse.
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
        state['sessions'][0]['title'] = 'Local One Updated'
        state['sessions'].append(row2)
        directory.sync(state['sessions'], state)
        service.db.execute("DELETE FROM history_local_rows WHERE id='local-2'")
        service.db.commit()
        assert catalog is not None
        _insert_native_rows(catalog, ws, [{'nativeIdentity': 'nat-2', 'title': 'Native Two'}])
        with catalog.connect() as ndb:
            ndb.execute("DELETE FROM native_rows WHERE identity='nat-1'")
            ndb.commit()

        r3 = directory.read_snapshot(state)
        try:
            assert r3.db._active() is raw_db1
            local_rows = dict(r3.db.execute('SELECT id, title FROM history_local_rows'))
            native_ids = {row[0] for row in r3.db.execute('SELECT identity FROM history_native.native_rows')}
            assert local_rows == {'local-1': 'Local One Updated'}
            assert native_ids == {'nat-2'}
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

        with pytest.raises(sqlite3.ProgrammingError):
            local_cur.fetchone()
        with pytest.raises(sqlite3.ProgrammingError):
            native_cur.fetchone()
        assert raw_db1.in_transaction is False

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

        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is raw_db1
            assert r2.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 4
            assert r2.db.execute('SELECT COUNT(*) FROM history_native.native_rows').fetchone()[0] == 4
        finally:
            r2.close()

        # Case 2: Retained exception traceback holding an open cursor across finally: close().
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


def test_read_snapshot_resets_callbacks_and_discards_tainted_connections(tmp_path: Path):
    service, directory, _catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        # 1. Clean read with callbacks/factories still reuses connection and resets them.
        traced: list[str] = []
        progress_hits: list[int] = []
        r1 = directory.read_snapshot(state)
        raw_db1 = r1.db._active()
        r1.db.set_trace_callback(traced.append)
        r1.db.set_progress_handler(lambda: (progress_hits.append(1), 0)[1], 1)
        r1.db.row_factory = sqlite3.Row
        r1.db.text_factory = bytes
        assert r1.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
        r1.close()

        traced_before = len(traced)
        progress_before = len(progress_hits)
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is raw_db1
            assert r2.db.row_factory is None
            assert r2.db.text_factory is str
            assert r2.db.execute('SELECT COUNT(*) FROM history_local_rows').fetchone()[0] == 1
        finally:
            r2.close()
        assert len(traced) == traced_before
        assert len(progress_hits) == progress_before

        # 2. UDF registration (including shadowing built-in lower()) taints and discards connection.
        r_udf = directory.read_snapshot(state)
        udf_db = r_udf.db._active()
        r_udf.db.create_function('lower', 1, lambda _s: 'SHADOWED')
        assert r_udf.db.execute("SELECT lower('ABC')").fetchone()[0] == 'SHADOWED'
        r_udf.close()
        with pytest.raises(sqlite3.ProgrammingError):
            udf_db.execute('SELECT 1')
        r_after_udf = directory.read_snapshot(state)
        try:
            assert r_after_udf.db.execute("SELECT lower('ABC')").fetchone()[0] == 'abc'
        finally:
            r_after_udf.close()

        # 3a. Persistent PRAGMA write via cursor().execute() alone taints & discards.
        r_cur_pragma = directory.read_snapshot(state)
        cur_pragma_db = r_cur_pragma.db._active()
        r_cur_pragma.db.cursor().execute('PRAGMA reverse_unordered_selects=ON')
        r_cur_pragma.close()
        with pytest.raises(sqlite3.ProgrammingError):
            cur_pragma_db.execute('SELECT 1')

        # 3b. Persistent PRAGMA write via direct db.execute() alone taints & discards.
        r_pragma = directory.read_snapshot(state)
        pragma_db = r_pragma.db._active()
        r_pragma.db.execute('PRAGMA busy_timeout=1')
        r_pragma.close()
        with pytest.raises(sqlite3.ProgrammingError):
            pragma_db.execute('SELECT 1')
        r_after_pragma = directory.read_snapshot(state)
        try:
            assert r_after_pragma.db.execute('PRAGMA reverse_unordered_selects').fetchone()[0] == 0
            assert r_after_pragma.db.execute('PRAGMA busy_timeout').fetchone()[0] == 5000
        finally:
            r_after_pragma.close()

        captured_factory_conns: list[sqlite3.Connection] = []
        r_factory = directory.read_snapshot(state)
        factory_db = r_factory.db._active()

        def capturing_factory(cursor, row):
            captured_factory_conns.append(cursor.connection)
            return row

        r_factory.db.row_factory = capturing_factory
        assert r_factory.db.execute('SELECT 1').fetchone() == (1,)
        r_factory.close()
        assert len(captured_factory_conns) == 1
        # Connection handed to a custom row_factory is discarded and closed, never reused.
        with pytest.raises(sqlite3.ProgrammingError):
            captured_factory_conns[0].execute('SELECT 1')
        with pytest.raises(sqlite3.ProgrammingError):
            factory_db.execute('SELECT 1')

        # 4. Transaction replacement + TEMP table + snapshot rebind(catalog2) taints and discards.
        catalog2 = NativeCatalog(service.data_dir / 'native-catalog-alt.sqlite3', tmp_path / 'amp-alt')
        _insert_native_rows(catalog2, ws, [{'nativeIdentity': 'alt-only', 'title': 'Alt'}], project='proj-alt')
        r_rebind = directory.read_snapshot(state)
        rebind_db = r_rebind.db._active()
        r_rebind.db.execute('CREATE TEMP TABLE temp_leak(x INT)')
        r_rebind.db.execute('COMMIT')
        r_rebind.bind(catalog2)
        r_rebind.db.execute('BEGIN')
        r_rebind.close()
        with pytest.raises(sqlite3.ProgrammingError):
            rebind_db.execute('SELECT 1')
        r_after_rebind = directory.read_snapshot(state)
        try:
            ids = {row[0] for row in r_after_rebind.db.execute('SELECT identity FROM history_native.native_rows')}
            assert ids == {'nat-1'}
            with pytest.raises(sqlite3.OperationalError):
                r_after_rebind.db.execute('SELECT * FROM temp_leak')
        finally:
            r_after_rebind.close()

        # 5. Direct unit check of reset_for_pool's PRAGMA database_list path identity guard.
        r_dbcheck = directory.read_snapshot(state)
        raw_dbcheck = r_dbcheck.db._active()
        assert raw_dbcheck.reset_for_pool(
            app_path=(service.data_dir / 'app.sqlite3').resolve(),
            native_path=str(catalog2.path.resolve()),
        ) is False
        r_dbcheck.close()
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

        # 2. Late return of an in-flight reader after bind(catalog2) is discarded, not pooled.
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

        # 3. directory.close() drains pooled connections and rejects late returns.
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


def test_read_snapshot_evicts_idle_pool_and_retries_on_file_replacement(tmp_path: Path, monkeypatch):
    service, directory, _catalog, state, _ws = _seed_directory(
        tmp_path, with_native=False, journal_mode='DELETE',
    )
    try:
        # 1. Leave an IDLE connection in the pool (and also hold a separate in-flight reader),
        #    replace app.sqlite3 with different contents, and verify BOTH idle eviction and late-return discard.
        r1 = directory.read_snapshot(state)
        idle_db = r1.db._active()
        in_flight = directory.read_snapshot(state)
        in_flight_db = in_flight.db._active()
        r1.close()
        assert len(directory._snapshot_pool) == 1

        app_path = service.data_dir / 'app.sqlite3'
        replacement = service.data_dir / 'app.sqlite3.new'
        with closing(sqlite3.connect(replacement)) as dst:
            service.db.backup(dst)
            dst.execute("UPDATE history_local_rows SET title = 'Replaced Idle Title' WHERE id = 'local-1'")
            dst.commit()
        os.replace(replacement, app_path)

        # Next checkout must evict and close idle_db from _snapshot_pool and read the replacement file.
        r2 = directory.read_snapshot(state)
        try:
            assert r2.db._active() is not idle_db
            with pytest.raises(sqlite3.ProgrammingError):
                idle_db.execute('SELECT 1')
            title = r2.db.execute("SELECT title FROM history_local_rows WHERE id = 'local-1'").fetchone()[0]
            assert title == 'Replaced Idle Title'
        finally:
            r2.close()

        in_flight.close()
        with pytest.raises(sqlite3.ProgrammingError):
            in_flight_db.execute('SELECT 1')

        # 2. Deterministic replacement during checkout triggers retry and returns the new file's data.
        orig_checkout = directory._checkout_snapshot_conn
        replaced_mid_checkout = False

        def checkout_with_mid_replace(*args, **kwargs):
            nonlocal replaced_mid_checkout
            entry = orig_checkout(*args, **kwargs)
            if not replaced_mid_checkout:
                replaced_mid_checkout = True
                rep2 = service.data_dir / 'app.sqlite3.new2'
                with closing(sqlite3.connect(rep2)) as dst:
                    service.db.backup(dst)
                    dst.execute("UPDATE history_local_rows SET title = 'Mid Checkout Title' WHERE id = 'local-1'")
                    dst.commit()
                os.replace(rep2, app_path)
            return entry

        monkeypatch.setattr(directory, '_checkout_snapshot_conn', checkout_with_mid_replace)
        r3 = directory.read_snapshot(state)
        try:
            title = r3.db.execute("SELECT title FROM history_local_rows WHERE id = 'local-1'").fetchone()[0]
            assert title == 'Mid Checkout Title'
        finally:
            r3.close()

        # 3. Mid-checkout atomic symlink retarget also triggers retry and reads the new target.
        if hasattr(os, 'symlink'):
            target_a = service.data_dir / 'target-a.sqlite3'
            target_b = service.data_dir / 'target-b.sqlite3'
            with closing(sqlite3.connect(target_a)) as dst_a, closing(sqlite3.connect(target_b)) as dst_b:
                service.db.backup(dst_a)
                dst_a.execute("UPDATE history_local_rows SET title = 'Symlink A' WHERE id = 'local-1'")
                dst_a.commit()
                service.db.backup(dst_b)
                dst_b.execute("UPDATE history_local_rows SET title = 'Symlink B' WHERE id = 'local-1'")
                dst_b.commit()
            link_tmp = service.data_dir / 'app.sqlite3.link'
            os.symlink(target_a, link_tmp)
            os.replace(link_tmp, app_path)
            # Warm pool on target_a.
            r_warm = directory.read_snapshot(state)
            try:
                assert r_warm.db.execute("SELECT title FROM history_local_rows WHERE id = 'local-1'").fetchone()[0] == 'Symlink A'
            finally:
                r_warm.close()

            retargeted = False

            def checkout_with_symlink_retarget(*args, **kwargs):
                nonlocal retargeted
                entry = orig_checkout(*args, **kwargs)
                if not retargeted:
                    retargeted = True
                    link_next = service.data_dir / 'app.sqlite3.link2'
                    os.symlink(target_b, link_next)
                    os.replace(link_next, app_path)
                return entry

            monkeypatch.setattr(directory, '_checkout_snapshot_conn', checkout_with_symlink_retarget)
            r4 = directory.read_snapshot(state)
            try:
                title = r4.db.execute("SELECT title FROM history_local_rows WHERE id = 'local-1'").fetchone()[0]
                assert title == 'Symlink B'
            finally:
                r4.close()
    finally:
        directory.close()
        service.db.close()


@pytest.mark.skipif(not Path('/proc/self/fd').exists(), reason='Requires /proc/self/fd to inspect unlinked SQLite temp files')
def test_read_snapshot_zero_etilqs_temp_files_on_large_sort(tmp_path: Path):
    service, directory, catalog, state, ws = _seed_directory(tmp_path, with_native=True)
    try:
        assert catalog is not None
        pad = 'x' * 1024
        _insert_native_rows(
            catalog,
            ws,
            [
                {'nativeIdentity': f'nat-bulk-{i:04d}', 'title': f'Bulk {i}', 'description': pad, 'updatedAt': float(i)}
                for i in range(3000)
            ],
        )

        # Positive control: with PRAGMA temp_store=FILE, the same DirectoryFacts sorted query opens an etilqs_ FD.
        with closing(sqlite3.connect(service.data_dir / 'app.sqlite3')) as control_db:
            control_db.execute('PRAGMA temp_store=FILE')
            control_db.execute('ATTACH DATABASE ? AS history_native', (str(catalog.path),))
            control_dir = HistoryDirectory(service, db=control_db, snapshot=True)
            control_dir._native_path = str(catalog.path.resolve())
            control_dir._native_namespace = catalog.namespace
            control_dir._frozen_state = state
            owner = SimpleNamespace(row_facts=lambda row, read, pins: (row, row.get('workspace'), ()))
            control_facts = DirectoryFacts(owner, control_dir, state)
            try:
                assert control_facts.has(0) is True
                assert _open_etilqs_fds(), 'Positive control failed to trigger temp_store=FILE spill'
            finally:
                control_facts.discard_block()

        # Under test: pooled read_snapshot (PRAGMA temp_store=MEMORY) opens ZERO etilqs_ FDs.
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
    res_db = task_resources.connect(tmp_path)
    try:
        assert res_db.execute('PRAGMA temp_store').fetchone()[0] == 2
        assert res_db.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'delete'
    finally:
        res_db.close()

    diag = Diagnostics(SimpleNamespace(data_dir=tmp_path, state={}, _deleted_session_ids=set()))
    with diag._db() as diag_db:
        assert diag_db.execute('PRAGMA temp_store').fetchone()[0] == 2

    store = ModelStore(tmp_path)
    try:
        assert store.db.execute('PRAGMA temp_store').fetchone()[0] == 2
    finally:
        store.close()
