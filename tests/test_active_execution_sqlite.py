"""Active plain-dict execution -> SQLite execution_rows (v3) sync, cooling, and non-hydrating reads."""
from __future__ import annotations

import copy
import sqlite3
import uuid

import pytest

from amplifier_web import execution, execution_store, execution_working_set, state_records
from amplifier_web.cold_display import MARKER, ColdRecord
from amplifier_web.event_log_view import EventLogView
from amplifier_web.service import AppService
from amplifier_web.session_projection import stored_execution


def _make_tree(sid: str, node_count: int = 160, retired_count: int = 10, *, running: bool = False):
    nodes = [
        {
            'id': f'node-{i}',
            'kind': 'tool',
            'sessionId': sid,
            'rootSessionId': sid,
            'turnId': 'turn-old' if i < node_count - 1 or not running else 'turn-live',
            'phase': 'running' if (running and i == node_count - 1) else 'completed',
            'label': 'bash',
            'tool': 'bash',
            'toolCallId': f'tc-{i}',
            'toolObservationId': str(uuid.UUID(int=i + 1)),
            'liveObservation': True,
            'revision': 1,
        }
        for i in range(node_count)
    ]
    turns = [{'id': 'turn-old', 'phase': 'completed', 'anchorMessageId': None}]
    if running:
        turns.append({'id': 'turn-live', 'phase': 'running', 'anchorMessageId': None})
    retired = [
        {
            'id': f'llm-{i}',
            'kind': 'llm',
            'sessionId': sid,
            'rootSessionId': sid,
            'producerId': 'prod-1',
            'phase': 'completed',
            'revision': 1,
            'usage': {'inputTokens': 100 + i, 'outputTokens': 20, 'totalTokens': 120 + i},
        }
        for i in range(retired_count)
    ]
    tree = {
        'nodes': nodes,
        'turns': turns,
        'retiredUsageNodes': retired,
        'currentTurnId': 'turn-live' if running else None,
        'aggregateUsage': execution.rollup([]),
    }
    return tree


def test_sync_tree_diff_syncs_appends_updates_deletes_and_reorders(tmp_path):
    db = sqlite3.connect(tmp_path / 'app.sqlite3')
    try:
        execution_store.initialize(db)
        tree = _make_tree('s1', node_count=20, retired_count=5)
        ref1 = execution_store.sync_tree(db, ('s1',), tree)
        assert ref1['executionProjection'] == 3
        assert ref1['incarnation'] == 1
        assert execution_store.current_generation(db, ref1, owner=('s1',)) == 1
        assert execution_store.row_counts(db, ref1, owner=('s1',)) == (20, 1)

        # Unchanged sync is a no-op: same incarnation, same generation.
        ref_noop = execution_store.sync_tree(db, ('s1',), tree, existing_ref=ref1)
        assert ref_noop == ref1
        assert execution_store.current_generation(db, ref_noop, owner=('s1',)) == 1

        # Append 1 node + mutate 1 existing node in place: preserves incarnation, bumps generation.
        tree2 = copy.deepcopy(tree)
        tree2['nodes'][5]['label'] = 'edited'
        tree2['nodes'].append({**tree['nodes'][-1], 'id': 'node-20', 'toolCallId': 'tc-20', 'toolObservationId': 'obs-20'})
        ref2 = execution_store.sync_tree(db, ('s1',), tree2, existing_ref=ref1)
        assert ref2['incarnation'] == 1
        assert execution_store.current_generation(db, ref2, owner=('s1',)) == 2
        assert execution_store.row_counts(db, ref2, owner=('s1',)) == (21, 1)
        mat2 = execution_store.materialize(db, ref2, owner=('s1',))
        assert mat2['nodes'][5]['label'] == 'edited'
        assert mat2['nodes'][-1]['id'] == 'node-20'

        # Delete 1 node: still preserves incarnation and exact remaining order.
        tree3 = copy.deepcopy(tree2)
        del tree3['nodes'][3]
        ref3 = execution_store.sync_tree(db, ('s1',), tree3, existing_ref=ref2)
        assert ref3['incarnation'] == 1
        assert execution_store.current_generation(db, ref3, owner=('s1',)) == 3
        assert execution_store.row_counts(db, ref3, owner=('s1',)) == (20, 1)
        assert execution_store.materialize(db, ref3, owner=('s1',)) == tree3

        # Reorder surviving nodes: bumps incarnation cleanly to preserve exact new order.
        tree4 = copy.deepcopy(tree3)
        tree4['nodes'][0], tree4['nodes'][1] = tree4['nodes'][1], tree4['nodes'][0]
        ref4 = execution_store.sync_tree(db, ('s1',), tree4, existing_ref=ref3)
        assert ref4['incarnation'] == 2
        assert execution_store.current_generation(db, ref4, owner=('s1',)) == 1
        assert execution_store.materialize(db, ref4, owner=('s1',)) == tree4

        # Middle-insertion of a brand-new node before existing nodes: bumps incarnation
        # so the inserted row stays at index 1 instead of sorting to the tail.
        tree5 = copy.deepcopy(tree4)
        tree5['nodes'].insert(1, {**tree['nodes'][0], 'id': 'node-mid', 'toolCallId': 'tc-mid', 'toolObservationId': str(uuid.UUID(int=999))})
        ref5 = execution_store.sync_tree(db, ('s1',), tree5, existing_ref=ref4)
        assert ref5['incarnation'] == 3
        assert execution_store.materialize(db, ref5, owner=('s1',)) == tree5
    finally:
        db.close()


async def test_active_plain_dict_execution_persists_to_sqlite_v3_and_promotes_to_working_execution(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Active SQLite v3'})
        row = app._session()
        sid = row['id']
        tree = _make_tree(sid, node_count=200, retired_count=5, running=True)
        expected = stored_execution(tree)
        # Assign without retaining a local reference so exclusively_owned() can promote on commit.
        row['execution'] = copy.deepcopy(expected)
        del tree

        app._publish_changes(sessions={sid})

        # Committed row uses SQLite v3, NOT a monolithic v1 $resource blob.
        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        ref = saved[MARKER]['execution']
        assert ref['executionProjection'] == 3
        assert ref['$sqliteExecution'] == sid
        assert execution_store.row_counts(app.db, ref, owner=(sid,)) == (200, 2)
        assert execution_store.materialize(app.db, ref, owner=(sid,)) == expected

        # Exclusively-owned lossless ColdRecord is immediately promoted to cold v3 on commit,
        # so the next execution write attaches WorkingExecution with only active rows.
        assert not dict.__contains__(row, 'execution')
        assert dict.get(row, MARKER)['execution'] == ref
        owner = execution_working_set.working(row)
        assert owner is not None
        assert len(owner.current['nodes']) == 1  # only the single running node!
        assert len(owner.current['turns']) == 1  # only turn-live!

        # Append one more node via WorkingExecution and commit: increments generation in-place.
        owner.current['nodes'].append({
            'id': 'node-200',
            'kind': 'tool',
            'sessionId': sid,
            'rootSessionId': sid,
            'turnId': 'turn-live',
            'phase': 'completed',
            'label': 'grep',
            'tool': 'grep',
            'toolCallId': 'tc-200',
            'toolObservationId': str(uuid.UUID(int=201)),
            'liveObservation': True,
            'revision': 1,
        })
        app._publish_changes(sessions={sid})
        assert execution_store.row_counts(app.db, ref, owner=(sid,)) == (201, 2)
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 2
    finally:
        await app.close()


async def test_borrowed_alias_stays_resident_and_diff_syncs_incrementally_into_sqlite_v3(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Borrowed alias v3'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=150, retired_count=10))
        # Hold a borrowed reference to a nested dict so exclusively_owned() is False!
        borrowed = row['execution']['retiredUsageNodes'][3]['usage']

        app._publish_changes(sessions={sid})
        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        ref = saved[MARKER]['execution']
        assert ref['executionProjection'] == 3
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 1
        # Borrowed alias kept row['execution'] resident (not cooled).
        assert dict.__contains__(row, 'execution')

        # Unchanged save reuses cached SqliteExecutionEntry without bumping generation.
        row['streaming'] = 'noop-exec'
        app._publish_changes(sessions={sid})
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 1

        # Nested mutation through the borrowed alias is detected and diff-synced in-place!
        borrowed['inputTokens'] = 999
        borrowed['totalTokens'] = 1019
        app._publish_changes(sessions={sid})
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 2
        mat = execution_store.materialize(app.db, ref, owner=(sid,))
        assert mat['retiredUsageNodes'][3]['usage']['inputTokens'] == 999

        # Once the borrowed alias is released (and chat unselected), idle retirement cools it to cold v3.
        del borrowed
        row.pop('streaming', None)
        app._state['selectedSessionId'] = None
        row['execution']['retiredUsageNodes'][3]['usage']['inputTokens'] = 1000
        row['execution']['retiredUsageNodes'][3]['usage']['totalTokens'] = 1020
        app._publish_changes(sessions={sid})
        app.cold_display.recent.clear()
        assert sid in app.cold_display.retire(force=True)
        assert not dict.__contains__(row, 'execution')
        assert dict.get(row, MARKER)['execution']['executionProjection'] == 3
        assert execution_store.materialize(app.db, ref, owner=(sid,))['retiredUsageNodes'][3]['usage']['inputTokens'] == 1000
    finally:
        await app.close()


async def test_lossy_canonical_history_stays_resident_while_persisting_canonical_rows_to_v3(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Canonical display rows'})
        row = app._session()
        sid = row['id']
        tree = stored_execution(_make_tree(sid, node_count=140, retired_count=5))
        # Add a canonicalHistory display-only node (stripped by stored_execution()).
        tree['nodes'].append({
            'id': 'canon-display-1',
            'kind': 'tool',
            'sessionId': sid,
            'rootSessionId': sid,
            'turnId': 'turn-old',
            'phase': 'completed',
            'canonicalHistory': True,
        })
        row['execution'] = tree
        del tree

        app._publish_changes(sessions={sid})
        # Display-only canonicalHistory row must NOT be dropped by cooling!
        assert dict.__contains__(row, 'execution')
        assert any(n['id'] == 'canon-display-1' for n in row['execution']['nodes'])
        # Yet durable storage IS SQLite v3 with only the 140 stored nodes!
        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        ref = saved[MARKER]['execution']
        assert ref['executionProjection'] == 3
        assert execution_store.row_counts(app.db, ref, owner=(sid,)) == (140, 1)
    finally:
        await app.close()


async def test_failed_save_rolls_back_sqlite_v3_and_retry_succeeds(tmp_path, monkeypatch):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Rollback safety'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5))
        borrowed = row['execution']['retiredUsageNodes'][0]['usage']
        app._publish_changes(sessions={sid})
        ref = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)[MARKER]['execution']
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 1

        borrowed['inputTokens'] = 777
        with monkeypatch.context() as patch:
            def boom(*args, **kwargs):
                raise sqlite3.OperationalError('synthetic save_working failure')
            patch.setattr(state_records, 'save_working', boom)
            with pytest.raises(sqlite3.OperationalError, match='synthetic save_working failure'):
                app._publish_changes(sessions={sid})

        # SQLite execution_rows and generation rolled back atomically!
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 1
        assert execution_store.materialize(app.db, ref, owner=(sid,))['retiredUsageNodes'][0]['usage']['inputTokens'] == 100

        # Retry succeeds and persists the mutation.
        app._publish_changes(sessions={sid})
        assert execution_store.current_generation(app.db, ref, owner=(sid,)) == 2
        assert execution_store.materialize(app.db, ref, owner=(sid,))['retiredUsageNodes'][0]['usage']['inputTokens'] == 777
    finally:
        await app.close()


async def test_duplicate_keys_or_resource_pointer_falls_back_cleanly_to_v1(tmp_path):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Legacy fallback'})
        row = app._session()
        sid = row['id']
        # Duplicate node IDs are rejected by execution_store.sync_tree() and must fall back cleanly.
        tree = stored_execution(_make_tree(sid, node_count=10, retired_count=130))
        tree['nodes'].append(copy.deepcopy(tree['nodes'][0]))
        row['execution'] = tree

        app._publish_changes(sessions={sid})
        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        ref = saved[MARKER]['execution']
        assert ref['executionProjection'] == 1
        assert '$resource' in ref
        assert not app.db.execute('SELECT 1 FROM execution_meta WHERE session_id=?', (sid,)).fetchone()
    finally:
        await app.close()


async def test_readonly_hot_callers_never_hydrate_cold_v3_or_drop_working_execution(tmp_path, monkeypatch):
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'No hydrate'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=160, retired_count=10, running=True))
        app._publish_changes(sessions={sid})
        assert not dict.__contains__(row, 'execution')
        owner = execution_working_set.working(row)
        assert owner is not None

        orig_getitem = ColdRecord.__getitem__
        def forbid_execution_hydrate(self_row, key):
            if self_row is row and key == 'execution':
                pytest.fail('Read-only caller hydrated ColdRecord execution!')
            return orig_getitem(self_row, key)

        with monkeypatch.context() as patch:
            patch.setattr(ColdRecord, '__getitem__', forbid_execution_hydrate)
            assert execution_working_set.counts(row) == (160, 2)
            assert execution_working_set.has_running_turn(row) is True
            proj = EventLogView.projection_input(row)
            assert len(proj['execution']['nodes']) == 160
            app.event_log_view._accept_work(row, [('events.jsonl', (1, 1, 1, 1))])
            assert row['workProjection']['receipt']['nodeCount'] == 160
            assert row['workProjection']['receipt']['turnCount'] == 2
            assert getattr(row, '_working_execution', None) is owner
            assert not dict.__contains__(row, 'execution')

            # Also verify has_running_turn returns False in O(1) when cold & pendingWork=False.
            owner.current['turns'][0]['phase'] = 'completed'
            owner.current['nodes'][0]['phase'] = 'completed'
            app._publish_changes(sessions={sid})
            del row._working_execution
            assert dict.get(row, MARKER)['execution']['pendingWork'] is False
            assert execution_working_set.has_running_turn(row) is False
            assert execution_working_set.counts(row) == (160, 2)
            assert not dict.__contains__(row, 'execution')
    finally:
        await app.close()


async def test_idle_retirement_after_inplace_v3_sync_commits_fresh_pending_flags(tmp_path):
    """Regression (Fable #1): ColdDisplay.retire() must never commit stale _exposed_v3_ref flags."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        # Direction A: stale True (hydrated while running -> completed -> retired -> pendingWork must be False).
        await app.dispatch('session.create', {'title': 'Stale true guard'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5, running=True))
        app._publish_changes(sessions={sid})
        assert not dict.__contains__(row, 'execution')
        assert dict.get(row, MARKER)['execution']['pendingWork'] is True

        # Explicit hydrate=True hydrates row['execution'] and captures _exposed_v3_ref with pendingWork=True.
        hydrated = app._session(sid, hydrate=True)
        assert dict.__contains__(hydrated, 'execution')
        # Keep a borrowed alias so the save stays resident and tests ColdDisplay.retire().
        alias = hydrated['execution']['turns'][-1]
        alias['phase'] = 'completed'
        hydrated['execution']['nodes'][-1]['phase'] = 'completed'
        app._publish_changes(sessions={sid})
        del alias
        app._state['selectedSessionId'] = None
        app.cold_display.recent.clear()
        assert sid in app.cold_display.retire(force=True)
        assert not dict.__contains__(hydrated, 'execution')

        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        assert saved[MARKER]['execution']['executionProjection'] == 3
        assert saved[MARKER]['execution']['pendingWork'] is False

        # Direction B: stale False (hydrated while idle -> gains running turn -> retired -> pendingWork must be True).
        hydrated2 = app._session(sid, hydrate=True)
        assert dict.__contains__(hydrated2, 'execution')
        alias2 = hydrated2['execution']['turns'][-1]
        alias2['phase'] = 'running'
        app._publish_changes(sessions={sid})
        del alias2
        app._state['selectedSessionId'] = None
        app.cold_display.recent.clear()
        assert sid in app.cold_display.retire(force=True)
        assert not dict.__contains__(hydrated2, 'execution')

        saved2 = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        assert saved2[MARKER]['execution']['executionProjection'] == 3
        assert saved2[MARKER]['execution']['pendingWork'] is True
    finally:
        await app.close()


async def test_cached_lossless_shortcut_never_drops_newly_added_plan(tmp_path):
    """Regression (Astra #2): adding execution['plan'] before an unchanged save must not cool away plan."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Plan guard'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5))
        alias = row['execution']['nodes'][0]
        app._publish_changes(sessions={sid})
        assert dict.__contains__(row, 'execution')

        # Add display-only plan and release alias; next unchanged save must NOT cool away plan!
        row['execution']['plan'] = {'items': [{'content': 'Step 1', 'status': 'pending'}]}
        del alias
        row['streaming'] = 'touch'
        app._publish_changes(sessions={sid})
        assert dict.__contains__(row, 'execution')
        assert row['execution']['plan'] == {'items': [{'content': 'Step 1', 'status': 'pending'}]}
    finally:
        await app.close()


async def test_has_running_turn_enforces_detached_generation_fence(tmp_path):
    """Regression (Astra #3): stale detached ColdRecord raises ValueError on has_running_turn()."""
    from amplifier_web.cold_display import detached

    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Detached fence'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5, running=True))
        app._publish_changes(sessions={sid})

        # Take detached snapshots both without and with _working_execution at generation 1.
        snap_cold = detached(row)
        owner = execution_working_set.working(row)
        snap_working = detached(row)

        # Advance SQLite to generation 2 by completing the running turn.
        owner.current['turns'][0]['phase'] = 'completed'
        owner.current['nodes'][0]['phase'] = 'completed'
        app._publish_changes(sessions={sid})

        with pytest.raises(ValueError):
            execution_working_set.has_running_turn(snap_cold)
        with pytest.raises(ValueError):
            execution_working_set.has_running_turn(snap_working)
    finally:
        await app.close()


async def test_counts_includes_admitted_display_only_rows_after_commit(tmp_path):
    """Regression (Astra #4 / Fable): admitted display-only active rows are not undercounted."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Display count'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5, running=True))
        app._publish_changes(sessions={sid})

        owner = execution_working_set.working(row)
        # Add an active canonicalHistory node (excluded from SQLite durable storage, kept in owner.current/admitted).
        owner.current['nodes'].append({
            'id': 'canon-live-1',
            'kind': 'tool',
            'sessionId': sid,
            'rootSessionId': sid,
            'turnId': 'turn-live',
            'phase': 'running',
            'canonicalHistory': True,
        })
        app._publish_changes(sessions={sid})

        snap = execution_working_set.readonly(row)
        assert execution_working_set.counts(row) == (len(snap['nodes']), len(snap['turns']))
        assert execution_working_set.counts(row) == (141, 2)
    finally:
        await app.close()


async def test_real_event_log_refresh_and_management_recovery_never_hydrate_cold_v3(tmp_path, monkeypatch):
    """Regression (Astra #1 / Fable): actual EventLogView.refresh(), _refresh_process(), and Management."""
    from amplifier_web.management import Management

    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Real callers'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=140, retired_count=5, running=True))
        app._publish_changes(sessions={sid})
        assert not dict.__contains__(row, 'execution')
        owner = execution_working_set.working(row)
        assert owner is not None

        orig_getitem = ColdRecord.__getitem__
        def forbid_execution_hydrate(self_row, key):
            if self_row is row and key == 'execution':
                pytest.fail('Enclosing caller hydrated ColdRecord execution!')
            return orig_getitem(self_row, key)

        mgr = app.management if app.management is not None else Management(app)
        with monkeypatch.context() as patch:
            patch.setattr(ColdRecord, '__getitem__', forbid_execution_hydrate)
            # 1. Real EventLogView.refresh() (explicit and passive).
            await app.event_log_view.refresh(sid)
            assert not dict.__contains__(row, 'execution')
            assert getattr(row, '_working_execution', None) is owner

            # 2. Real Management.settle_interrupted_configuration() with an error record.
            rec = {'id': 'op-1', 'state': {'phase': 'error', 'effect': 'unknown', 'recoveryRequired': True}}
            mgr.settle_interrupted_configuration(row, rec)
            assert not dict.__contains__(row, 'execution')
            assert getattr(row, '_working_execution', None) is owner

            # 2b. Also exercise the probe_session / configuration_idle branch when NO turn is running.
            owner.current['turns'][0]['phase'] = 'completed'
            owner.current['nodes'][0]['phase'] = 'completed'
            app._publish_changes(sessions={sid})
            row['status'] = 'working'  # causes configuration_idle(probe_session) to return False after inspecting it
            mgr.settle_interrupted_configuration(row, rec)
            assert not dict.__contains__(row, 'execution')
            assert getattr(row, '_working_execution', None) is owner
            row['status'] = 'idle'

            # 3. Real passive process-refresh admission path if available.
            app.event_log_view.start()
            await app.event_log_view.refresh(sid, passive=True)
            assert not dict.__contains__(row, 'execution')
            assert getattr(row, '_working_execution', None) is owner
    finally:
        await app.close()


async def test_incremental_nodes_fast_path_runs_and_matches_stored_execution(tmp_path, monkeypatch):
    """Verify _try_incremental_nodes_update handles tail appends/edits without calling sync_tree."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Incremental nodes'})
        row = app._session()
        sid = row['id']
        row['execution'] = stored_execution(_make_tree(sid, node_count=160, retired_count=5, running=True))
        alias = row['execution']['nodes'][0]
        app._publish_changes(sessions={sid})
        ref = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)[MARKER]['execution']
        assert dict.__contains__(row, 'execution')

        sync_calls = []
        orig_sync = execution_store.sync_tree
        def spy_sync(*args, **kwargs):
            sync_calls.append(1)
            return orig_sync(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(execution_store, 'sync_tree', spy_sync)
            # Append a tail tool node and edit the last node in place -> must use incremental fast path!
            row['execution']['nodes'].append({
                'id': 'tail-inc-1', 'kind': 'tool', 'sessionId': sid, 'rootSessionId': sid,
                'turnId': 'turn-live', 'phase': 'completed', 'label': 'grep', 'tool': 'grep',
                'toolCallId': 'tc-tail-1', 'toolObservationId': str(uuid.UUID(int=77777)),
                'liveObservation': True, 'revision': 1,
            })
            app._publish_changes(sessions={sid})
            assert sync_calls == []
            assert execution_store.materialize(app.db, ref, owner=(sid,)) == stored_execution(row['execution'])
        del alias
    finally:
        await app.close()


async def test_incremental_edge_cases_fall_back_cleanly_to_exact_stored_execution(tmp_path):
    """Regressions for Astra's 3 incremental chunk edge cases (must always match stored_execution)."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        # Case 1: Removing a retired receipt still backed by a live LLM node retains all 130 receipts.
        await app.dispatch('session.create', {'title': 'Edge 1'})
        r1 = app._session()
        sid1 = r1['id']
        live_llm = {
            'id': 'llm-live-0', 'kind': 'llm', 'sessionId': sid1, 'rootSessionId': sid1,
            'turnId': 'turn-old', 'producerId': 'prod-1', 'phase': 'completed', 'revision': 1,
            'liveObservation': True, 'usage': {'inputTokens': 50, 'outputTokens': 10, 'totalTokens': 60},
        }
        tree1 = _make_tree(sid1, node_count=5, retired_count=129)
        tree1['nodes'].append(live_llm)
        tree1['retiredUsageNodes'].append({
            'id': 'llm-live-0', 'kind': 'llm', 'sessionId': sid1, 'rootSessionId': sid1,
            'turnId': 'turn-old', 'producerId': 'prod-1', 'phase': 'completed', 'revision': 1,
            'usage': {'inputTokens': 50, 'outputTokens': 10, 'totalTokens': 60},
        })
        r1['execution'] = tree1
        alias1 = r1['execution']['nodes'][0]
        app._publish_changes(sessions={sid1})
        # Remove the retired receipt while live_llm stays in nodes -> accounting_projection must keep 130!
        r1['execution']['retiredUsageNodes'].pop()
        app._publish_changes(sessions={sid1})
        ref1 = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid1)[MARKER]['execution']
        mat1 = execution_store.materialize(app.db, ref1, owner=(sid1,))
        assert mat1 == stored_execution(r1['execution'])
        assert len(mat1['retiredUsageNodes']) == 130
        del alias1

        # Case 2: Inserting a retired receipt at index 127 of 128 crosses a chunk boundary -> exact order preserved.
        await app.dispatch('session.create', {'title': 'Edge 2'})
        r2 = app._session()
        sid2 = r2['id']
        r2['execution'] = stored_execution(_make_tree(sid2, node_count=5, retired_count=128))
        alias2 = r2['execution']['nodes'][0]
        app._publish_changes(sessions={sid2})
        r2['execution']['retiredUsageNodes'].insert(127, {
            'id': 'llm-inserted-127', 'kind': 'llm', 'sessionId': sid2, 'rootSessionId': sid2,
            'producerId': 'prod-1', 'phase': 'completed', 'revision': 1,
            'usage': {'inputTokens': 1, 'outputTokens': 1, 'totalTokens': 2},
        })
        app._publish_changes(sessions={sid2})
        ref2 = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid2)[MARKER]['execution']
        mat2 = execution_store.materialize(app.db, ref2, owner=(sid2,))
        assert mat2 == stored_execution(r2['execution'])
        assert mat2['retiredUsageNodes'][127]['id'] == 'llm-inserted-127'
        assert mat2['retiredUsageNodes'][128]['id'] == 'llm-127'
        del alias2

        # Case 3: Removing a canonicalHistory live node that superseded a rev-1 receipt to rev-2 reverts to rev-1.
        await app.dispatch('session.create', {'title': 'Edge 3'})
        r3 = app._session()
        sid3 = r3['id']
        tree3 = stored_execution(_make_tree(sid3, node_count=140, retired_count=10))
        tree3['nodes'].append({
            'id': 'llm-0', 'kind': 'llm', 'sessionId': sid3, 'rootSessionId': sid3,
            'turnId': 'turn-old', 'producerId': 'prod-1', 'phase': 'completed', 'revision': 2,
            'liveObservation': True, 'canonicalHistory': True,
            'usage': {'inputTokens': 999, 'outputTokens': 1, 'totalTokens': 1000},
        })
        r3['execution'] = tree3
        app._publish_changes(sessions={sid3})
        ref3 = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid3)[MARKER]['execution']
        assert execution_store.materialize(app.db, ref3, owner=(sid3,))['retiredUsageNodes'][0]['revision'] == 2

        # Remove the canonicalHistory node -> rev must revert cleanly to 1!
        r3['execution']['nodes'].pop()
        app._publish_changes(sessions={sid3})
        ref3_after = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid3)[MARKER]['execution']
        mat3 = execution_store.materialize(app.db, ref3_after, owner=(sid3,))
        assert mat3 == stored_execution(r3['execution'])
        assert mat3['retiredUsageNodes'][0]['revision'] == 1
    finally:
        await app.close()


async def test_embedded_resource_pointer_falls_back_cleanly_without_v3_rows(tmp_path):
    """An embedded $resource dict inside an execution node must roll back SAVEPOINT and fall back."""
    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        await app.dispatch('session.create', {'title': 'Embedded ptr fallback'})
        row = app._session()
        sid = row['id']
        tree = stored_execution(_make_tree(sid, node_count=10, retired_count=130))
        tree['nodes'][0] = {'id': 'legacy-node', 'kind': 'tool', 'turnId': 'turn-old', 'phase': 'completed', 'blob': {'$resource': 'deadbeef'}}
        row['execution'] = tree
        app._publish_changes(sessions={sid})
        saved = next(s for s in state_records.load(app.db)['sessions'] if s['id'] == sid)
        assert saved[MARKER]['execution']['executionProjection'] == 1
        assert not app.db.execute('SELECT 1 FROM execution_meta WHERE session_id=?', (sid,)).fetchone()
    finally:
        await app.close()
