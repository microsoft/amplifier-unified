"""Regression tests for Stage 4 steady-state background loop optimizations."""
from __future__ import annotations

import json
import shutil
import sqlite3

import pytest
from amplifier_web import effective_index, resource_files, storage_migration
from amplifier_web.automatic_naming import AutomaticNaming
from amplifier_web.automatic_naming_query import candidate_page
from amplifier_web.native_catalog import NativeCatalog
from amplifier_web.performance_diagnostics import PerformanceDiagnostics
from amplifier_web.service import AppService
from amplifier_web.shell_query_model import ShellQueryModel, durable_stamp, file_id


async def test_shell_query_model_reuses_temp_effective_index_and_releases_wal_snapshot(tmp_path):
    app = AppService(data_dir=tmp_path)
    try:
        app.db.commit()

        app_path = app.data_dir / 'app.sqlite3'
        files = [file_id(app_path), None]
        state = {
            key: app._state[key]
            for key in ('attentionRead', 'hiddenNativeSessions', 'hiddenNativeWorkspaces')
            if key in app._state
        }
        durable = durable_stamp(app.db, None, 'naming_candidates', {})
        inputs = {
            'operation': 'naming_candidates',
            'args': {'cursor': 0},
            'live': {},
            'notices': [],
            'native': {'path': None, 'namespace': None},
            'durable': durable,
            'files': files,
            'state': state,
        }

        model = ShellQueryModel(app.data_dir, keep_connection=True)
        try:
            res1 = model.project(inputs)
            assert res1['status'] == 'complete'
            assert model._db is not None
            assert not model._db.in_transaction
            assert model._directory is not None
            first_fence = getattr(model._directory, '_effective_index_fence', None)
            assert first_fence is not None

            # Read-only guarantee on main DB still holds without PRAGMA query_only=ON.
            with pytest.raises(sqlite3.OperationalError, match='readonly'):
                model._db.execute('DELETE FROM history_local_rows')

            # Second call reuses the warm connection & TEMP index with the same fence.
            res2 = model.project(inputs)
            assert res2['status'] == 'complete'
            assert not model._db.in_transaction
            assert getattr(model._directory, '_effective_index_fence', None) == first_fence

            # WAL read snapshot is NOT held open between calls: writer can TRUNCATE checkpoint.
            app.db.execute(
                "INSERT INTO history_observation_revisions(collection, revision) VALUES('root_navigation', 1) "
                "ON CONFLICT(collection) DO UPDATE SET revision = revision + 1"
            )
            app.db.commit()
            chk = app.db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
            assert chk[0] == 0

            # Stale durable stamp returns retry, rolls back cleanly, and invalidates fence.
            res_stale = model.project(inputs)
            assert res_stale['status'] == 'retry'
            assert not model._db.in_transaction

            # Updated durable stamp rebuilds the TEMP index cleanly; an unrelated
            # history_observation_revisions write does not bump history_local_epoch.
            inputs_fresh = {**inputs, 'durable': durable_stamp(app.db, None, 'naming_candidates', {})}
            res3 = model.project(inputs_fresh)
            assert res3['status'] == 'complete'
            assert getattr(model._directory, '_effective_index_fence', None) == first_fence

            # An actual write to history_local_rows advances history_local_epoch and changes the fence.
            await app.dispatch('session.create', {'title': 'Epoch test chat'})
            app._publish_changes(sessions={app.state['selectedSessionId']})
            inputs_after_local = {**inputs, 'durable': durable_stamp(app.db, None, 'naming_candidates', {})}
            res4 = model.project(inputs_after_local)
            assert res4['status'] == 'complete'
            assert getattr(model._directory, '_effective_index_fence', None) != first_fence
        finally:
            model.close()
    finally:
        await app.close()


async def test_shell_query_model_interrupted_temp_rebuild_never_returns_mismatched_receipt(tmp_path, monkeypatch):
    app = AppService(data_dir=tmp_path)
    try:
        app.db.commit()
        app_path = app.data_dir / 'app.sqlite3'
        state = {
            key: app._state[key]
            for key in ('attentionRead', 'hiddenNativeSessions', 'hiddenNativeWorkspaces')
            if key in app._state
        }
        inputs = {
            'operation': 'naming_candidates',
            'args': {'cursor': 0},
            'live': {},
            'notices': [],
            'native': {'path': None, 'namespace': None},
            'durable': durable_stamp(app.db, None, 'naming_candidates', {}),
            'files': [file_id(app_path), None],
            'state': state,
        }

        # Simulate SQLite aborting the outer BEGIN transaction on an interruption
        # during TEMP rebuild: effective_index MUST propagate instead of running
        # fallback SQL outside the pinned snapshot and returning a stale receipt.
        orig_rebuild = effective_index._rebuild

        def interrupting_rebuild(directory):
            directory.db.execute('ROLLBACK')
            raise sqlite3.OperationalError('interrupted')

        monkeypatch.setattr(effective_index, '_rebuild', interrupting_rebuild)
        model = ShellQueryModel(app.data_dir, keep_connection=True)
        try:
            with pytest.raises(sqlite3.OperationalError, match='interrupted'):
                model.project(inputs)
            assert model._db is None  # Connection closed cleanly on failure.

            # Subsequent call with normal rebuild succeeds cleanly.
            monkeypatch.setattr(effective_index, '_rebuild', orig_rebuild)
            res = model.project(inputs)
            assert res['status'] == 'complete'
        finally:
            model.close()
    finally:
        await app.close()


def test_candidate_page_preserves_identity_on_local_native_id_collision(tmp_path):
    from tests.test_stage2c_effective_index import _seed_corpus

    app_db, _cat, hd, state, now = _seed_corpus(tmp_path)
    try:
        # Pick an eligible unshadowed native chat on page 0 and persist an unrelated
        # local chat sharing its exact public ID into history_local_rows!
        baseline = candidate_page(hd, state, 0)
        assert baseline
        local_ids = {s['id'] for s in state['sessions']}
        target = next(r for r in baseline if r['id'] not in local_ids)
        colliding_id = target['id']
        native_project = target['nativeProject']
        native_identity = target['nativeIdentity']
        colliding_local = {
            'id': colliding_id,
            'title': 'Unrelated local collision',
            'workspace': str(tmp_path),
            'createdAt': now + 1000,
            'updatedAt': now + 1000,
            'recentActivityAt': now + 1000,
            'sessionKind': 'root',
            'historyManaged': True,
            'nameSource': 'manual',
            'autoName': False,
        }
        # Also add both legacy compatibility identity forms:
        # 1) explicit nativeProject + runtimeSessionId (no nativeIdentity key)
        # 2) workspace-derived project + runtimeSessionId (no nativeProject/nativeIdentity keys)
        legacy_explicit = {
            'id': 'legacy-explicit-1',
            'title': '',
            'workspace': str(tmp_path),
            'nativeProject': native_project,
            'runtimeSessionId': 'legacy-rt-explicit',
            'createdAt': now + 2000,
            'updatedAt': now + 2000,
            'recentActivityAt': now + 2000,
            'sessionKind': 'root',
            'historyManaged': True,
            'autoName': True,
        }
        legacy_derived = {
            'id': 'legacy-derived-1',
            'title': '',
            'workspace': str(tmp_path),
            'runtimeSessionId': 'legacy-rt-derived',
            'createdAt': now + 2001,
            'updatedAt': now + 2001,
            'recentActivityAt': now + 2001,
            'sessionKind': 'root',
            'historyManaged': True,
            'autoName': True,
        }
        col_state = {
            **state,
            'sessions': [*state['sessions'], colliding_local, legacy_explicit, legacy_derived],
        }
        hd.sync(col_state['sessions'], col_state)
        app_db.commit()
        effective_index.invalidate(hd)

        page = candidate_page(hd, col_state, 0)
        # Must NEVER return the unrelated local chat (which lacks nativeProject).
        for row in page:
            assert row.get('title') != 'Unrelated local collision'

        # Exact parity against canonical directory.select(where, ...).
        from amplifier_web.session_identity import native_id, project as session_project
        where = (
            "history_managed AND native_project IS NOT NULL AND session_kind='root' "
            "AND COALESCE(auto_name,1) AND available "
            "AND COALESCE(name_source,'') NOT IN ('manual','generated') "
            "AND COALESCE(title_source,'') NOT IN ('manual','generated')"
        )
        order = 'COALESCE(recent,created,0) DESC,ordinal,id'
        expected = hd.select(where, limit=32, offset=0, order=order, state=col_state)
        assert [
            (r['id'], session_project(r), native_id(r)) for r in page
        ] == [
            (r['id'], session_project(r), native_id(r)) for r in expected
        ]
        # Confirm both legacy compatibility chats AND the colliding native chat are present.
        returned_ids = {r['id'] for r in page}
        assert 'legacy-explicit-1' in returned_ids
        assert 'legacy-derived-1' in returned_ids
        assert any(
            r['id'] == colliding_id and r.get('nativeProject') == native_project and r.get('nativeIdentity') == native_identity
            for r in page
        )
    finally:
        app_db.close()


async def test_automatic_naming_backoff_reset_and_transient_failure_no_backoff(tmp_path, monkeypatch):
    app = AppService(data_dir=tmp_path)
    try:
        app.queue_clients['client-1'] = object()
        app.state.setdefault('sharedHistory', {})['loading'] = False
        clock = [100.0]

        async def ready(_session):
            return True

        naming = AutomaticNaming(app, provider_ready=ready, clock=lambda: clock[0])
        scans = []
        fail_next = [True]

        async def fake_read(service, cursor, *, query_model=None, status_out=None):
            scans.append(cursor)
            if status_out is not None:
                status_out['ok'] = not fail_next[0]
            return []

        monkeypatch.setattr('amplifier_web.automatic_naming_query.read_candidates', fake_read)

        try:
            # Transient deferred/failed read must NOT trigger backoff (keeps 15s cadence).
            await naming.schedule()
            assert len(scans) == 1
            assert naming._idle_backoff == 15
            assert naming.next_scan == pytest.approx(115.0)

            # Successful empty lap backs off from 15s to 60s.
            fail_next[0] = False
            clock[0] = 115.0
            await naming.schedule()
            assert len(scans) == 2
            assert naming._idle_backoff == 60
            assert naming.next_scan == pytest.approx(175.0)

            # At +15s, still backed off -> no scan!
            clock[0] = 130.0
            await naming.schedule()
            assert len(scans) == 2

            # A durable DB commit changes the catalog stamp -> wakes immediately at +15s!
            app.db.execute("UPDATE history_directory_layout SET revision = revision + 1 WHERE version = 1")
            app.db.commit()
            await naming.schedule()
            assert len(scans) == 3
            assert naming._idle_backoff == 60
        finally:
            naming.close()
    finally:
        await app.close()


async def test_storage_gc_sweep_limit_bounds_live_root_walks_on_retained_file_store(tmp_path, monkeypatch):
    from tests.test_resource_cleanup_progress import close as close_gc_app
    from tests.test_resource_cleanup_progress import setup as setup_gc_app

    app, keep, _garbage = setup_gc_app(tmp_path)
    app.performance_diagnostics = PerformanceDiagnostics()
    try:
        retained = [keep]
        for i in range(450):
            retained.append(resource_files.put(app.db, {'retained': i}))
        app.db.execute(
            "INSERT INTO client_views(id, value) VALUES('all_keep', ?)",
            (json.dumps(retained),),
        )
        app.db.commit()

        # With BACKGROUND_PRUNE_LIMIT = 250 applied to BOTH indexed and filesystem sweeps,
        # 452 retained files take 2 sweep pages -> at most 3 live_roots() walks total
        # (vs 5+ walks when filesystem sweep was hardcoded to 128).
        monkeypatch.setattr(storage_migration, 'BACKGROUND_PRUNE_LIMIT', 250)
        await storage_migration._maintenance_async(app)
        assert app._resource_scan_status['complete']
        live_walk_count = app.performance_diagnostics.operations['storage.gc.roots.live']['count']
        assert live_walk_count <= 3, f'Expected <=3 storage.gc.roots.live walks, got {live_walk_count}'
        # Every retained resource must still exist!
        assert app.db.execute('SELECT COUNT(*) FROM state_resources').fetchone()[0] == 451
    finally:
        await close_gc_app(app)


def test_sweep_unindexed_locked_unlink_limit_counts_attempts_including_enoent(tmp_path, monkeypatch):
    from pathlib import Path
    from tests.test_resource_cleanup_progress import setup as setup_gc_app

    app, _keep, _garbage = setup_gc_app(tmp_path)
    try:
        directory = resource_files.root(app.db)
        for i in range(20):
            (directory / (format(i, '064x') + '.json')).write_text('{}')
        attempts = []
        orig_unlink = Path.unlink

        def disappearing_unlink(self, *args, **kwargs):
            attempts.append(self.name)
            orig_unlink(self, *args, **kwargs)
            raise FileNotFoundError(self)

        monkeypatch.setattr(Path, 'unlink', disappearing_unlink)
        app.db.execute('BEGIN IMMEDIATE')
        try:
            cursor, status = resource_files.sweep_unindexed_locked(
                app.db, None, limit=100, unlink_limit=5
            )
            if cursor is not None:
                cursor.close()
        finally:
            app.db.rollback()
        assert len(attempts) == 5
        assert status['removed'] == 0
        assert status['complete'] is False
    finally:
        app.db.close()


def test_native_catalog_batch_connection_and_zero_write_warm_recovery(tmp_path, monkeypatch):
    from tests.test_native_warm_recovery import seed_canonical, warm

    home, _, catalog_path, project = seed_canonical(tmp_path, 4)
    base = home / 'projects' / project / 'sessions'
    shutil.rmtree(base / 'saved-00002')

    # Spy on recovery_begin to prove bounded projects (<= 8192 rows) take the 0-write path.
    begin_calls = []
    orig_begin = NativeCatalog.recovery_begin

    def spy_begin(self, *args, **kwargs):
        begin_calls.append(args)
        return orig_begin(self, *args, **kwargs)

    monkeypatch.setattr(NativeCatalog, 'recovery_begin', spy_begin)

    index = warm(home, catalog_path, monkeypatch)
    try:
        token = None
        for _ in range(50):
            token, _ = index.scan_changes(since=token)
            if index._recovery is None:
                break
        assert index._recovery is None
        assert begin_calls == [], 'Small project should not write to native_recovery_stages'
        remaining = {row['nativeIdentity'] for row in index._catalog.page(project=project, limit=10)}
        assert remaining == {'saved-00000', 'saved-00001', 'saved-00003'}
        # existing_identities returns current {identity: kind} map.
        present = index._catalog.existing_identities(project, ['saved-00000', 'saved-00002'])
        assert present == {'saved-00000': 'root'}
    finally:
        index.close()

    # Giant project fallback: when project_identities returns None, SQL staging is used.
    shutil.rmtree(base / 'saved-00003')
    monkeypatch.setattr(NativeCatalog, 'project_identities', lambda self, project, *, limit=8193: None)
    index2 = warm(home, catalog_path, monkeypatch)
    try:
        token = None
        for _ in range(50):
            token, _ = index2.scan_changes(since=token)
            if index2._recovery is None:
                break
        assert index2._recovery is None
        assert len(begin_calls) == 1
        remaining = {row['nativeIdentity'] for row in index2._catalog.page(project=project, limit=10)}
        assert remaining == {'saved-00000', 'saved-00001'}
    finally:
        index2.close()


def test_native_catalog_batch_connection_reuses_and_closes(tmp_path):
    cat = NativeCatalog(tmp_path / 'native.sqlite3', tmp_path)
    seen_ids = []
    with cat.batch_connection() as outer_db:
        with cat.connect() as db1:
            seen_ids.append(id(db1))
        with cat.connect() as db2:
            seen_ids.append(id(db2))
        assert seen_ids == [id(outer_db), id(outer_db)]
    # After exiting batch_connection, thread-local connection is closed & cleared.
    assert getattr(cat._local, 'db', None) is None
    with cat.connect() as db3:
        assert id(db3) != seen_ids[0]
