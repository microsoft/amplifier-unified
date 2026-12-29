"""Stage 9 regression tests: WorkingExecution retention, simultaneous v3 incremental sync, and v3 native_activity."""
import copy
import sqlite3

import pytest
from amplifier_web import (
    execution,
    execution_preparation,
    execution_store,
    execution_working_set,
    native_activity,
    session_projection,
)
from amplifier_web.cold_display import MARKER, ColdRecord
from amplifier_web.service import AppService
from amplifier_web.session_warmup import SessionWarmup


def _make_v3_tree(sid: str, *, num_nodes: int = 150, num_retired: int = 150) -> dict:
    turns = [{'id': 'turn-0', 'phase': 'completed', 'anchorMessageId': 'web-msg-0'}]
    nodes = [
        {
            'id': f'tool-{i}',
            'kind': 'tool',
            'turnId': 'turn-0',
            'phase': 'completed',
            'detail': {'values': [i]},
        }
        for i in range(num_nodes)
    ]
    nodes.append(
        {
            'id': 'llm-seed',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'completed',
            'endedAt': 10.0,
            'revision': 1,
            'usage': {'inputTokens': 12, 'outputTokens': 8, 'totalTokens': 20},
        }
    )
    retired = [
        {
            'id': f'ret-{i}',
            'sessionId': sid,
            'kind': 'llm',
            'phase': 'completed',
            'revision': 1,
            'endedAt': float(i + 1),
            'usage': {'inputTokens': 1, 'outputTokens': 1, 'totalTokens': 2},
        }
        for i in range(num_retired)
    ]
    tree = {
        'nodes': nodes,
        'turns': turns,
        'retiredUsageNodes': retired,
        'currentTurnId': None,
    }
    execution.refresh_usage(tree)
    return tree


async def _seed_cold_v3_service(tmp_path, monkeypatch, *, num_nodes: int = 150):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'native'))
    home = tmp_path / 'app'
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    workspace = tmp_path / 'work'
    workspace.mkdir()
    seed = AppService(home, workspace=workspace)
    try:
        await seed.dispatch('session.create', {'title': 'Stage 9 cold v3'})
        session = seed._session()
        sid = session['id']
        session['messages'] = [
            {'id': 'web-msg-0', 'nativeIndex': 0, 'role': 'user', 'text': 'hello ' * 4000}
        ]
        session['execution'] = _make_v3_tree(sid, num_nodes=num_nodes)
        seed._publish_changes(sessions={sid})
    finally:
        await seed.close()

    app = AppService(home, workspace=workspace)
    await app.dispatch('session.create', {'title': 'Other foreground chat'})
    session = app._session(sid, hydrate=False)
    with monkeypatch.context() as retire_ctx:
        retire_ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
        app.cold_display.retire(force=True)
    assert isinstance(session, ColdRecord)
    assert not dict.__contains__(session, 'execution')
    assert not dict.__contains__(session, 'messages')
    assert dict.get(session, MARKER, {}).get('execution', {}).get('executionProjection') == 3
    return app, sid, session


async def test_session_warmup_preserves_working_execution_and_cold_messages(tmp_path, monkeypatch):
    """SessionWarmup must not hydrate cold execution or idle messages during prewarm lifecycle."""
    app, sid, session = await _seed_cold_v3_service(tmp_path, monkeypatch)
    try:
        owner = execution_working_set.working(session)
        assert owner is not None
        assert not dict.__contains__(session, 'execution')
        assert not dict.__contains__(session, 'messages')

        class _FakeRuntime:
            async def prewarm(self, source, emit):
                await emit('runtime.status', {'status': 'starting', 'detail': 'warming'})
                await emit('runtime.status', {'status': 'stopped', 'detail': 'idle'})
                await emit('runtime.status', {'status': 'ready', 'runtimeSessionId': 'rt-1'})

            async def close(self):
                pass

        app.runtime = _FakeRuntime()
        warmup = SessionWarmup(app)

        real_getitem = ColdRecord.__getitem__

        def guard_getitem(row, key):
            if row is session and key in {'execution', 'messages'}:
                pytest.fail(f'SessionWarmup unexpectedly hydrated cold field {key!r}')
            return real_getitem(row, key)

        with monkeypatch.context() as guard:
            guard.setattr(ColdRecord, '__getitem__', guard_getitem)
            await warmup.run(sid)

        assert not dict.__contains__(session, 'execution')
        assert not dict.__contains__(session, 'messages')
        assert getattr(session, '_working_execution', None) is owner
        assert session.get('preparation', {}).get('status') == 'ready'
        assert session.get('runtimeSessionId') == 'rt-1'
    finally:
        await app.close()


async def test_session_state_and_runtime_dependencies_and_config_refresh_keep_working_execution(
    tmp_path, monkeypatch,
):
    """session_state(), runtime.dependencies, and _refresh_claimed_configuration must not hydrate resident records."""
    app, sid, session = await _seed_cold_v3_service(tmp_path, monkeypatch)
    try:
        owner = execution_working_set.working(session)
        assert owner is not None

        # 1. session_state() returns full materialized snapshot without mutating/hydrating resident row.
        state_payload = app.session_state(sid)
        assert len(state_payload['sessions']) == 1
        snap = state_payload['sessions'][0]
        assert len(snap['execution']['nodes']) == 151
        assert len(snap['messages']) == 1
        assert not any(k.startswith('_cold') for k in snap)
        assert not dict.__contains__(session, 'execution')
        assert not dict.__contains__(session, 'messages')
        assert getattr(session, '_working_execution', None) is owner

        # 2. runtime.dependencies action checks session without hydrating.
        from amplifier_web import artifact_runtime

        async def fake_discover(*_a, **_kw):
            return {'ok': True}

        monkeypatch.setattr(artifact_runtime, 'discover', fake_discover)
        dep_result = await app.dispatch('runtime.dependencies', {'sessionId': sid})
        assert dep_result['accepted'] is True
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        # 3. _refresh_claimed_configuration keeps execution cold on both normal and error paths.
        class _StopRuntime:
            def __init__(self, fail=False):
                self.fail = fail

            async def stop(self, identity, reason=None):
                if self.fail:
                    raise RuntimeError('stop failed')

            async def close(self):
                pass

        app.runtime = _StopRuntime(fail=False)
        session['configurationPending'] = True
        session['configurationPendingRevision'] = 3
        await app._refresh_claimed_configuration(sid, 3)
        assert session['configurationPending'] is False
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        app.runtime = _StopRuntime(fail=True)
        await app._refresh_claimed_configuration(sid, 4)
        assert session['configurationRefresh']['phase'] == 'error'
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner
    finally:
        await app.close()


async def test_live_clients_session_endpoints_keep_working_execution_cold(tmp_path, monkeypatch):
    """GET /api/sessions/{id}, POST /api/sessions/{id}/commands, and SSE /events must not hydrate execution."""
    from aiohttp.test_utils import TestClient, TestServer
    from amplifier_web.auth import control_token
    from amplifier_web.server import create_app

    app, sid, _ = await _seed_cold_v3_service(tmp_path, monkeypatch)
    home, workspace = app.data_dir, tmp_path / 'work'
    await app.close()

    web_app = await create_app(
        home, preload_providers=False, workspace=workspace, voice=False, background_updates=False,
    )
    service = web_app['service']
    session = service._session(sid, hydrate=False)
    with monkeypatch.context() as retire_ctx:
        retire_ctx.setattr(service.cold_display, 'RECENT_LIMIT', 0)
        service.cold_display.retire(force=True)
    owner = execution_working_set.working(session)
    assert owner is not None
    assert not dict.__contains__(session, 'execution')

    auth = {'Authorization': f'Bearer {control_token(home)}'}
    async with TestClient(TestServer(web_app)) as client:
        attach = await client.post(
            '/api/clients/attach',
            headers=auth,
            json={'clientId': 'stage9-client', 'includeState': False},
        )
        assert attach.status == 200, await attach.text()
        cid = (await attach.json())['clientId']
        headers = {**auth, 'X-Amplifier-Client': cid}

        resp = await client.get(f'/api/sessions/{sid}', headers=headers)
        assert resp.status == 200
        body = await resp.json()
        assert len(body['session']['execution']['nodes']) == 151
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        cmd = await client.post(
            f'/api/sessions/{sid}/commands',
            headers=headers,
            json={'id': 'cmd-rename-1', 'action': 'session.rename', 'args': {'title': 'Renamed Cold'}},
        )
        assert cmd.status == 200
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        async with client.get(f'/api/sessions/{sid}/events', headers=headers) as sse:
            assert sse.status == 200
            chunk = await sse.content.readline()
            assert chunk.startswith(b'event: snapshot')
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner


def _init_plain_prep_db(sid: str):
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = _make_v3_tree(sid, num_nodes=140, num_retired=140)
    session = ColdRecord({'id': sid, 'runtimeSessionId': 'rt', 'workspace': '/w'}, db=db)
    session['execution'] = tree
    prep = execution_preparation.ExecutionPreparation()
    pending = {}
    prep.stored(db, session, tree, pending, use_sqlite=True)
    entry = pending[sid].sqlite_entry
    prep.references[sid] = entry
    db.commit()
    assert entry.chunk_state is not None
    assert entry.chunk_state.canonical_retired is True
    return db, session, tree, prep, entry


def test_incremental_sqlite_update_handles_simultaneous_nodes_and_retired_changes(monkeypatch):
    """Simultaneous tail node + retiredUsageNodes appends use replace_records() and match full sync_tree()."""
    sid = 'sess-both'
    db, session, tree, prep, _ = _init_plain_prep_db(sid)
    try:
        new_node = {
            'id': 'llm-new-1',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'liveObservation': True,
            'phase': 'completed',
            'revision': 1,
            'endedAt': 500.0,
            'usage': {'inputTokens': 50, 'outputTokens': 25, 'totalTokens': 75},
        }
        new_ret = {
            'id': 'ret-extra-1',
            'sessionId': sid,
            'kind': 'llm',
            'phase': 'completed',
            'revision': 1,
            'endedAt': 499.0,
            'usage': {'inputTokens': 5, 'outputTokens': 5, 'totalTokens': 10},
        }
        expected_tree = copy.deepcopy(tree)
        expected_tree['nodes'].append(copy.deepcopy(new_node))
        expected_tree['retiredUsageNodes'].append(copy.deepcopy(new_ret))
        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(expected_tree),
        )
        expected_mat = execution_store.materialize(expected_db, expected_ref)

        tree['nodes'].append(copy.deepcopy(new_node))
        tree['retiredUsageNodes'].append(copy.deepcopy(new_ret))
        with monkeypatch.context() as guard:
            def forbid_sync_tree(*_a, **_kw):
                pytest.fail('Simultaneous tail delta unexpectedly fell back to full sync_tree()')

            guard.setattr(execution_store, 'sync_tree', forbid_sync_tree)
            pending = {}
            _, ref = prep.stored(db, session, tree, pending, use_sqlite=True)
        db.commit()
        actual_mat = execution_store.materialize(db, ref)
        assert actual_mat == expected_mat
        # New live node added an extra receipt beyond tree['retiredUsageNodes'], so canonical_retired drops to False.
        assert pending[sid].sqlite_entry.chunk_state.canonical_retired is False
    finally:
        db.close()


def test_incremental_sqlite_update_simultaneous_matching_live_and_retired_key(monkeypatch):
    """When a new retired row and new live node share (sessionId, id), staged_retired serves as prior."""
    sid = 'sess-match'
    db, session, tree, prep, _ = _init_plain_prep_db(sid)
    try:
        # Case A: live node's canonical receipt matches the newly appended retired row identically.
        live_row = {
            'id': 'llm-shared',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'liveObservation': True,
            'phase': 'completed',
            'revision': 2,
            'endedAt': 600.0,
            'usage': {'inputTokens': 30, 'outputTokens': 10, 'totalTokens': 40},
        }
        canonical_receipt = session_projection.accounting_projection(
            {'retiredUsageNodes': [], 'nodes': [live_row]}
        )[0]
        expected_tree = copy.deepcopy(tree)
        expected_tree['nodes'].append(copy.deepcopy(live_row))
        expected_tree['retiredUsageNodes'].append(copy.deepcopy(canonical_receipt))
        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(expected_tree),
        )
        expected_mat = execution_store.materialize(expected_db, expected_ref)

        tree['nodes'].append(copy.deepcopy(live_row))
        tree['retiredUsageNodes'].append(copy.deepcopy(canonical_receipt))
        with monkeypatch.context() as guard:
            guard.setattr(
                execution_store,
                'sync_tree',
                lambda *_a, **_kw: pytest.fail('Expected incremental replace_records'),
            )
            pending = {}
            _, ref = prep.stored(db, session, tree, pending, use_sqlite=True)
        db.commit()
        assert execution_store.materialize(db, ref) == expected_mat
        # Receipt matched staged_retired identically, so canonical_retired remains True!
        assert pending[sid].sqlite_entry.chunk_state.canonical_retired is True

        # Case B: live node supersedes a newly appended older retired row with the same (sessionId, id).
        older_retired = {
            'id': 'llm-superseded',
            'sessionId': sid,
            'kind': 'llm',
            'phase': 'running',
            'revision': 1,
            'usage': {'inputTokens': 5, 'outputTokens': 1, 'totalTokens': 6},
        }
        newer_live = {
            'id': 'llm-superseded',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'liveObservation': True,
            'phase': 'completed',
            'revision': 2,
            'endedAt': 700.0,
            'usage': {'inputTokens': 50, 'outputTokens': 20, 'totalTokens': 70},
        }
        prep.references[sid] = pending[sid].sqlite_entry
        expected_tree2 = copy.deepcopy(tree)
        expected_tree2['nodes'].append(copy.deepcopy(newer_live))
        expected_tree2['retiredUsageNodes'].append(copy.deepcopy(older_retired))
        expected_db2 = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db2)
        expected_ref2 = execution_store.sync_tree(
            expected_db2, (sid,), session_projection.stored_execution(expected_tree2),
        )
        expected_mat2 = execution_store.materialize(expected_db2, expected_ref2)

        tree['nodes'].append(copy.deepcopy(newer_live))
        tree['retiredUsageNodes'].append(copy.deepcopy(older_retired))
        with monkeypatch.context() as guard:
            guard.setattr(
                execution_store,
                'sync_tree',
                lambda *_a, **_kw: pytest.fail('Expected incremental replace_records for Case B'),
            )
            pending2 = {}
            _, ref2 = prep.stored(db, session, tree, pending2, use_sqlite=True)
        db.commit()
        assert execution_store.materialize(db, ref2) == expected_mat2
        # Live node overwrote staged_retired with newer receipt, so canonical_retired drops to False.
        assert pending2[sid].sqlite_entry.chunk_state.canonical_retired is False
    finally:
        db.close()


def test_incremental_sqlite_update_falls_back_on_prefix_collision_or_duplicate_live_key():
    """Prefix live-node collision or duplicate live keys in dirty tail must fall back cleanly to full sync."""
    sid = 'sess-fallback'
    db, session, tree, prep, _ = _init_plain_prep_db(sid)
    try:
        # Add a live llm node in chunk 0 (unchanged prefix), then save to establish chunk_state.
        prefix_live = {
            'id': 'prefix-llm',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'liveObservation': True,
            'phase': 'completed',
            'revision': 2,
            'endedAt': 100.0,
            'usage': {'inputTokens': 10, 'outputTokens': 5, 'totalTokens': 15},
        }
        prefix_receipt = session_projection.accounting_projection(
            {'retiredUsageNodes': [], 'nodes': [prefix_live]}
        )[0]
        tree['nodes'][0] = prefix_live
        tree['retiredUsageNodes'].append(copy.deepcopy(prefix_receipt))
        pending0 = {}
        prep.stored(db, session, tree, pending0, use_sqlite=True)
        prep.references[sid] = pending0[sid].sqlite_entry
        db.commit()

        # Mutate BOTH tail node AND the prefix-colliding retired row: must fall back safely and match canonical.
        tree['nodes'].append({'id': 'tail-tool', 'kind': 'tool', 'turnId': 'turn-0', 'phase': 'completed'})
        tree['retiredUsageNodes'][-1]['revision'] = 3
        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(tree),
        )
        expected_mat = execution_store.materialize(expected_db, expected_ref)

        pending1 = {}
        _, ref1 = prep.stored(db, session, tree, pending1, use_sqlite=True)
        db.commit()
        assert execution_store.materialize(db, ref1) == expected_mat
    finally:
        db.close()


def test_native_activity_v3_avoids_full_materialize_and_preserves_exact_edge_cases(monkeypatch):
    """v3 native_activity fast path skips full materialize and matches plain dict on edge cases."""
    sid = 'sess-na-v3'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = _make_v3_tree(sid, num_nodes=140, num_retired=140)
    # Include tricky node shapes: explicit phase=None with status='running', falsy nativeHistory values,
    # and a non-object usage field on a tool node.
    tree['nodes'].append(
        {
            'id': 'llm-null-phase',
            'kind': 'llm',
            'turnId': 'turn-0',
            'phase': None,
            'status': 'running',
            'usage': {'inputTokens': 7, 'outputTokens': 3, 'totalTokens': 10},
        }
    )
    tree['nodes'].append(
        {
            'id': 'tool-falsy-nh-list',
            'kind': 'tool',
            'turnId': 'turn-0',
            'phase': 'completed',
            'nativeHistory': [],
            'usage': 'not-an-object',
        }
    )
    tree['nodes'].append(
        {
            'id': 'tool-falsy-nh-zero',
            'kind': 'tool',
            'turnId': 'turn-0',
            'phase': 'completed',
            'nativeHistory': 0,
        }
    )
    ref = execution_store.import_tree(db, (sid,), tree)
    db.commit()

    session = ColdRecord(
        {
            'id': sid,
            'messages': [{'id': 'web-msg-0', 'nativeIndex': 0, 'role': 'user', 'text': 'hi'}],
            MARKER: {'execution': copy.deepcopy(ref)},
        },
        db=db,
    )
    # Shadowed native activity (anchorMessageId maps to web-msg-0 already owned by turn-0).
    activity = {
        'nodes': [{'id': 'native-tool', 'kind': 'tool', 'turnId': 'native-turn', 'phase': 'completed'}],
        'turns': [
            {
                'id': 'native-turn',
                'nativeHistory': True,
                'nativeIndex': 0,
                'anchorMessageId': 'native-only',
                'phase': 'completed',
            }
        ],
        'diagnostics': ['shadowed-v3'],
    }
    expected = {
        'id': sid,
        'execution': execution_working_set.snapshot(session),
        'messages': copy.deepcopy(session['messages']),
    }
    native_activity.apply_activity(expected, activity)

    owner = execution_working_set.working(session)
    with monkeypatch.context() as guard:
        guard.setattr(
            execution_store,
            'materialize',
            lambda *_a, **_kw: pytest.fail('v3 native_activity unexpectedly materialized full execution'),
        )
        native_activity.apply_activity(session, activity)

    assert not dict.__contains__(session, 'execution')
    assert getattr(session, '_working_execution', None) is owner
    assert execution_working_set.snapshot(session) == expected['execution']
    assert session['historyActivity'] == expected['historyActivity']
    db.close()


def test_native_activity_v3_falls_back_on_truthy_nonboolean_native_history():
    """Truthy non-boolean nativeHistory values (e.g. [1]) in SQLite v3 must trigger full _apply_activity fallback."""
    sid = 'sess-na-v3-truthy'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = _make_v3_tree(sid, num_nodes=140, num_retired=140)
    tree['nodes'].append(
        {
            'id': 'tool-truthy-nh-list',
            'kind': 'tool',
            'turnId': 'turn-0',
            'phase': 'completed',
            'nativeHistory': [1],
        }
    )
    ref = execution_store.import_tree(db, (sid,), tree)
    db.commit()
    activity = {
        'nodes': [{'id': 'native-tool', 'kind': 'tool', 'turnId': 'native-turn', 'phase': 'completed'}],
        'turns': [
            {
                'id': 'native-turn',
                'nativeHistory': True,
                'nativeIndex': 0,
                'anchorMessageId': 'native-only',
                'phase': 'completed',
            }
        ],
        'diagnostics': ['truthy-v3'],
    }
    session = ColdRecord(
        {
            'id': sid,
            'messages': [{'id': 'web-msg-0', 'nativeIndex': 0, 'role': 'user', 'text': 'hi'}],
            MARKER: {'execution': copy.deepcopy(ref)},
        },
        db=db,
    )
    expected = {
        'id': sid,
        'execution': execution_working_set.snapshot(session),
        'messages': copy.deepcopy(session['messages']),
    }
    native_activity.apply_activity(expected, activity)
    native_activity.apply_activity(session, activity)
    assert dict.__contains__(session, 'execution')
    assert session['execution'] == expected['execution']
    db.close()


async def test_live_clients_events_corrupt_cold_body_does_not_leak_subscriber(tmp_path, monkeypatch):
    """A corrupt cold body on GET /api/sessions/{id}/events must fail cleanly without leaking queues."""
    from aiohttp.test_utils import TestClient, TestServer
    from amplifier_web.auth import control_token
    from amplifier_web.server import create_app

    app, sid, _ = await _seed_cold_v3_service(tmp_path, monkeypatch)
    home, workspace = app.data_dir, tmp_path / 'work'
    await app.close()

    web_app = await create_app(
        home, preload_providers=False, workspace=workspace, voice=False, background_updates=False,
    )
    service = web_app['service']
    session = service._session(sid, hydrate=False)
    dict.setdefault(session, MARKER, {})['configuration'] = {'$resource': '0' * 64}

    auth = {'Authorization': f'Bearer {control_token(home)}'}
    async with TestClient(TestServer(web_app)) as client:
        attach = await client.post(
            '/api/clients/attach',
            headers=auth,
            json={'clientId': 'stage9-corrupt-client', 'includeState': False},
        )
        assert attach.status == 200
        headers = {**auth, 'X-Amplifier-Client': (await attach.json())['clientId']}

        for _ in range(3):
            resp = await client.get(f'/api/sessions/{sid}/events', headers=headers)
            assert resp.status >= 400
        assert len(service.queues) == 0


def test_incremental_sqlite_update_distinguishes_int_and_float_receipt_types(monkeypatch):
    """Simultaneous retired (int 1) + live node (float 1.0) must override staged receipt and mark non-canonical."""
    import json

    sid = 'sess-num-type'
    db, session, tree, prep, _ = _init_plain_prep_db(sid)
    try:
        retired_int = {
            'id': 'llm-type',
            'sessionId': sid,
            'kind': 'llm',
            'phase': 'completed',
            'revision': 1,
            'usage': {'inputTokens': 1},
        }
        live_float = {
            'id': 'llm-type',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'liveObservation': True,
            'phase': 'completed',
            'revision': 1,
            'usage': {'inputTokens': 1.0},
        }
        expected_tree = copy.deepcopy(tree)
        expected_tree['nodes'].append(copy.deepcopy(live_float))
        expected_tree['retiredUsageNodes'].append(copy.deepcopy(retired_int))
        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(expected_tree),
        )
        expected_json = json.dumps(
            execution_store.materialize(expected_db, expected_ref), sort_keys=True, separators=(',', ':'),
        )

        tree['nodes'].append(copy.deepcopy(live_float))
        tree['retiredUsageNodes'].append(copy.deepcopy(retired_int))
        with monkeypatch.context() as guard:
            guard.setattr(
                execution_store,
                'sync_tree',
                lambda *_a, **_kw: pytest.fail('Expected incremental replace_records'),
            )
            pending = {}
            _, ref = prep.stored(db, session, tree, pending, use_sqlite=True)
        db.commit()
        actual_json = json.dumps(
            execution_store.materialize(db, ref), sort_keys=True, separators=(',', ':'),
        )
        assert actual_json == expected_json
        assert pending[sid].sqlite_entry.chunk_state.canonical_retired is False
    finally:
        db.close()


def test_native_activity_v3_structured_ended_at_and_tool_to_llm_order_and_read_budget():
    """Verify structured endedAt ({}/[]), tool->llm fold order, and ReadBudget parity on v3 native_activity."""
    sid = 'sess-na-edge'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = {
        'nodes': [
            {'id': 'n0', 'kind': 'tool', 'turnId': 't0', 'phase': 'completed', 'usage': {'costUsd': 0.1}},
            {'id': 'n1', 'kind': 'llm', 'turnId': 't0', 'phase': 'completed', 'usage': {'costUsd': 0.2}},
            {'id': 'n2', 'kind': 'llm', 'turnId': 't0', 'phase': 'completed', 'usage': {'costUsd': 0.3}},
            {'id': 'n3', 'kind': 'llm', 'turnId': 't0', 'status': 'running', 'endedAt': {}},
            {'id': 'n4', 'kind': 'llm', 'turnId': 't0', 'status': 'running', 'endedAt': []},
        ],
        'turns': [{'id': 't0', 'phase': 'completed', 'anchorMessageId': None}],
        'retiredUsageNodes': [],
        'currentTurnId': None,
    }
    ref = execution_store.import_tree(db, (sid,), tree)
    db.commit()

    session = ColdRecord({'id': sid, 'messages': [], MARKER: {'execution': copy.deepcopy(ref)}}, db=db)
    owner = execution_working_set.working(session)
    # Mutate stored tool 'n0' into an llm node to verify IEEE-754 fold order (0.1 + 0.2 + 0.3 = 0.6000000000000001).
    owner.record('nodes', '["n0"]')['kind'] = 'llm'
    expected = {'id': sid, 'execution': execution_working_set.snapshot(session), 'messages': []}
    native_activity.apply_activity(expected, {'nodes': [], 'turns': []})
    native_activity.apply_activity(session, {'nodes': [], 'turns': []})
    assert not dict.__contains__(session, 'execution')
    assert execution_working_set.snapshot(session)['aggregateUsage'] == expected['execution']['aggregateUsage']
    assert expected['execution']['aggregateUsage']['tokenPendingCalls'] == 2
    assert expected['execution']['aggregateUsage']['costPendingCalls'] == 2
    assert expected['execution']['aggregateUsage']['costUsd'] == pytest.approx(0.6)
    assert execution_working_set.snapshot(session)['aggregateUsage']['costUsd'] == (0.1 + 0.2 + 0.3)

    # Direct overlay replacement of an unadmitted stored tool node into an llm node must also preserve fold order.
    unadmitted_session = ColdRecord({'id': sid, 'messages': [], MARKER: {'execution': copy.deepcopy(ref)}}, db=db)
    unadmitted_owner = execution_working_set.working(unadmitted_session)
    unadmitted_owner.current['nodes'].append(dict(tree['nodes'][0], kind='llm'))
    unadmitted_expected = {'id': sid, 'execution': execution_working_set.snapshot(unadmitted_session), 'messages': []}
    native_activity.apply_activity(unadmitted_expected, {'nodes': [], 'turns': []})
    native_activity.apply_activity(unadmitted_session, {'nodes': [], 'turns': []})
    assert not dict.__contains__(unadmitted_session, 'execution')
    assert execution_working_set.snapshot(unadmitted_session)['aggregateUsage'] == unadmitted_expected['execution']['aggregateUsage']
    assert execution_working_set.snapshot(unadmitted_session)['aggregateUsage']['costUsd'] == (0.1 + 0.2 + 0.3)

    # Oversized top-level field with generation fence must still enforce ReadBudget.
    big_tree = {**tree, 'oversizedField': 'x' * (4 * 1024 * 1024)}
    big_ref = execution_store.import_tree(db, ('sess-big',), big_tree)
    big_gen = execution_store.current_generation(db, big_ref, owner=('sess-big',))
    db.commit()
    big_session = ColdRecord(
        {'id': 'sess-big', 'messages': [], MARKER: {'execution': copy.deepcopy(big_ref)}}, db=db,
    )
    big_session._sqlite_generation = big_gen
    with pytest.raises(ValueError, match='byte budget'):
        native_activity.apply_activity(big_session, {'nodes': [], 'turns': []})
    db.close()


def test_incremental_sqlite_update_falls_back_on_prefix_live_key_collision_and_mixed_key_receipt():
    """Prefix live-key collisions and mixed-key receipt dicts must fall back cleanly to full sync."""
    sid = 'sess-prefix-collide'
    db, session, tree, prep, _ = _init_plain_prep_db(sid)
    try:
        base_live = {
            'id': 'x',
            'sessionId': sid,
            'rootSessionId': sid,
            'turnId': 'turn-0',
            'kind': 'llm',
            'producerId': 'p',
            'revision': 1,
            'liveObservation': True,
            'phase': 'completed',
            'usage': {'inputTokens': 1},
        }
        tree['nodes'][0] = copy.deepcopy(base_live)
        tree['retiredUsageNodes'].append(
            session_projection.accounting_projection({'nodes': [base_live]})[0],
        )
        pending = {}
        prep.stored(db, session, tree, pending, use_sqlite=True)
        db.commit()
        prep.references[sid] = pending[sid].sqlite_entry

        # Simultaneous retired update + tail liveObservation sharing prefix live key (sid, 'x').
        tree['retiredUsageNodes'][0]['revision'] = 2
        tree['nodes'].append({**base_live, 'revision': 2, 'observation': True, 'usage': {'inputTokens': 99}})

        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(copy.deepcopy(tree)),
        )
        expected_mat = execution_store.materialize(expected_db, expected_ref)
        expected_db.close()

        pending2 = {}
        _, ref = prep.stored(db, session, tree, pending2, use_sqlite=True)
        db.commit()
        actual_mat = execution_store.materialize(db, ref)
        assert actual_mat == expected_mat
        assert actual_mat['nodes'][0]['usage']['inputTokens'] == 99

        # Mixed-key receipt dict (int + str keys) must not raise TypeError during receipt comparison.
        db2, session2, tree2, prep2, _ = _init_plain_prep_db('sess-mixed-keys')
        try:
            mixed = {
                'id': 'mx',
                'sessionId': 'sess-mixed-keys',
                'rootSessionId': 'sess-mixed-keys',
                'turnId': 'turn-0',
                'kind': 'llm',
                'revision': 1,
                'liveObservation': True,
                'phase': 'failed',
                'failure': {1: 'a', 'b': 2},
            }
            tree2['nodes'].append(copy.deepcopy(mixed))
            p1 = {}
            prep2.stored(db2, session2, tree2, p1, use_sqlite=True)
            db2.commit()
            prep2.references['sess-mixed-keys'] = p1['sess-mixed-keys'].sqlite_entry

            tree2['nodes'][-1]['revision'] = 2
            p2 = {}
            _, ref2 = prep2.stored(db2, session2, tree2, p2, use_sqlite=True)
            db2.commit()
            mat2 = execution_store.materialize(db2, ref2)
            assert any(r.get('id') == 'mx' and r.get('revision') == 2 for r in mat2['retiredUsageNodes'])
        finally:
            db2.close()
    finally:
        db.close()


def test_incremental_sqlite_update_rejects_ambiguous_raw_id_across_chunk_boundary():
    """Filtered nativeHistory row sharing an id with a later ordinary node must never hide deletion."""
    sid = 'sess-dup-raw-id'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    prep = execution_preparation.ExecutionPreparation()
    session = {'id': sid}
    tree = {
        'turns': [{'id': 'turn-0', 'phase': 'completed'}],
        'nodes': [
            *[{'id': f't-{i}', 'kind': 'tool', 'turnId': 'turn-0', 'phase': 'completed'} for i in range(127)],
            {'id': 'same', 'kind': 'tool', 'turnId': 'turn-0', 'nativeHistory': True},
            {'id': 'same', 'kind': 'tool', 'turnId': 'turn-0', 'phase': 'completed'},
        ],
        'retiredUsageNodes': [
            {
                'id': 'ret-0',
                'sessionId': sid,
                'kind': 'llm',
                'phase': 'completed',
                'revision': 1,
                'usage': {'inputTokens': 10},
            },
        ],
        'currentTurnId': None,
    }
    try:
        p1 = {}
        prep.stored(db, session, tree, p1, use_sqlite=True)
        db.commit()
        prep.references[sid] = p1[sid].sqlite_entry

        tree['nodes'].pop()
        tree['retiredUsageNodes'][0]['revision'] = 2

        expected_db = sqlite3.connect(':memory:')
        execution_store.initialize(expected_db)
        expected_ref = execution_store.sync_tree(
            expected_db, (sid,), session_projection.stored_execution(copy.deepcopy(tree)),
        )
        expected_mat = execution_store.materialize(expected_db, expected_ref)
        expected_db.close()

        p2 = {}
        _, ref = prep.stored(db, session, tree, p2, use_sqlite=True)
        db.commit()
        actual_mat = execution_store.materialize(db, ref)
        assert len(actual_mat['nodes']) == 127
        assert actual_mat == expected_mat
    finally:
        db.close()


def test_native_activity_v3_nan_parity():
    """NaN in usage or endedAt must preserve exact Python rollup semantics via full JSON decode."""
    sid = 'sess-nan'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = {
        'nodes': [
            {
                'id': 'n0',
                'kind': 'llm',
                'turnId': 't0',
                'phase': 'completed',
                'usage': {'inputTokens': 5, 'outputTokens': 2, 'cacheWriteTokens': float('nan')},
            },
            {
                'id': 'n1',
                'kind': 'llm',
                'turnId': 't0',
                'status': 'running',
                'endedAt': float('nan'),
            },
        ],
        'turns': [{'id': 't0', 'phase': 'completed', 'anchorMessageId': None}],
        'retiredUsageNodes': [],
        'currentTurnId': None,
    }
    ref = execution_store.import_tree(db, (sid,), tree)
    db.commit()

    session = ColdRecord({'id': sid, 'messages': [], MARKER: {'execution': copy.deepcopy(ref)}}, db=db)
    expected = {'id': sid, 'execution': execution_working_set.snapshot(session), 'messages': []}
    native_activity.apply_activity(expected, {'nodes': [], 'turns': []})
    native_activity.apply_activity(session, {'nodes': [], 'turns': []})
    assert not dict.__contains__(session, 'execution')
    assert execution_working_set.snapshot(session)['aggregateUsage'] == expected['execution']['aggregateUsage']
    db.close()


async def test_execution_ingest_detaches_nested_payload_so_promotion_succeeds(tmp_path, monkeypatch):
    """execution.ingest must detach nested dicts/lists from payload so exclusively_owned() promotes on runtime saves."""
    from amplifier_web import cold_display, execution

    app, sid, _ = await _seed_cold_v3_service(tmp_path, monkeypatch)
    try:
        session = app._session(sid, hydrate=True)
        assert dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is None

        # Simulate on_runtime_event keeping `payload` alive on the stack during save/committed().
        payload = {
            'id': 'stage10-llm-1',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'producerId': 'prod-stage10',
            'phase': 'running',
            'liveObservation': True,
            'revision': 1,
            'usage': {'inputTokens': 42, 'outputTokens': 10},
            'failure': {'code': 'none', 'tags': ['a', 'b']},
            'assignmentReservation': {'slots': 1},
        }
        assert execution.ingest(session, payload) is True
        assert cold_display.exclusively_owned(session, 'execution') is True
        # Mutating the caller's payload after ingest must never alter stored execution state.
        payload['usage']['inputTokens'] = 999999
        assert session['execution']['nodes'][-1]['usage']['inputTokens'] == 42

        # End-to-end via on_runtime_event: must promote hydrated execution back to cold v3 + WorkingExecution!
        live_payload = {
            'id': 'stage10-llm-2',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'producerId': 'prod-stage10',
            'phase': 'running',
            'liveObservation': True,
            'revision': 1,
            'usage': {'inputTokens': 100, 'outputTokens': 25},
        }
        await app.on_runtime_event('execution.event', live_payload)
        await app._flush_pending_progress()
        assert not dict.__contains__(session, 'execution'), (
            'on_runtime_event save must promote hydrated execution into cold v3 / WorkingExecution'
        )
        assert getattr(session, '_working_execution', None) is not None
    finally:
        await app.close()


async def test_default_session_operations_coordination_and_browser_state_preserve_working_execution(
    tmp_path, monkeypatch,
):
    """Default _session(), ensure_loaded(), operations.sources(), coordination.snapshot(), and browser_state(session_id=) stay cold."""
    app, sid, _ = await _seed_cold_v3_service(tmp_path, monkeypatch)
    try:
        session = app._session(sid)
        assert not dict.__contains__(session, 'execution')
        assert not dict.__contains__(session, 'messages')
        owner = execution_working_set.working(session)
        assert owner is not None

        await app.history.ensure_loaded(sid)
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        _ = app.operations.sources(sid)
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        _ = app.coordination.snapshot({'sessionId': sid}, include_results=False)
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        src = app.collaboration.source({'sessionId': sid}, 'agent', sid)
        assert src is session
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        auth_target = app.collaboration.authorize(session, {'sessionId': sid})
        assert auth_target is session
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner

        # browser_state(session_id=sid) must keep WorkingExecution intact AND match hydrated output!
        cold_snap = app.browser_state(session_id=sid)
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner
        cold_row = next(r for r in cold_snap['sessions'] if r['id'] == sid)
        assert not any(k.startswith('_cold') for k in cold_row)
        assert len(cold_row['execution']['nodes']) >= 128

        # Hydrate explicitly and compare browser_state(session_id=sid) output for exact parity.
        app._session(sid, hydrate=True)
        assert dict.__contains__(session, 'execution')
        hot_snap = app.browser_state(session_id=sid)
        hot_row = next(r for r in hot_snap['sessions'] if r['id'] == sid)
        assert cold_row == hot_row
    finally:
        await app.close()


def test_execution_ingest_detaches_immutable_tuples_for_exclusively_owned():
    """Nested tuples of immutables in event payloads must be detached so exclusively_owned() succeeds."""
    from amplifier_web import cold_display, execution

    session = {'id': 's-tuple'}
    event = {'id': 'n-tuple', 'kind': 'tool', 'input': {'tags': ('a', 'b')}}
    assert execution.ingest(session, event) is True
    assert session['execution']['nodes'][0]['input']['tags'] == ('a', 'b')
    assert session['execution']['nodes'][0]['input']['tags'] is not event['input']['tags']
    assert cold_display.exclusively_owned(session, 'execution') is True


async def test_corrupt_cold_body_fails_before_mutating_takeover_or_voice_delegate(tmp_path, monkeypatch):
    """Unreadable cold bodies must fail before mutating session.takeover or voice_delegate state/receipts."""
    from amplifier_web.resource_files import root
    from amplifier_web.service import AppService

    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        for name in ('other', 'take', 'voice'):
            row = app._new_session({})
            row.update(
                id=name,
                runtimeSessionId=name,
                status='idle',
                approvals=[],
                workers=[],
                messages=[{'id': f'{name}-{n}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': n} for n in range(80)],
                execution={'nodes': [], 'turns': []},
                configuration={'plan': {'tools': ['t' * 20000]}},
            )
            app.state['sessions'].append(row)
        app.state['selectedSessionId'] = 'other'
        app._publish()
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)

        take_row = app._session('take')
        take_row['ownership'] = {'status': 'blocked', 'reason': 'busy'}
        take_row['error'] = 'original error'
        take_path = root(app.db) / (dict.get(take_row, MARKER)['messages']['$resource'] + '.json')
        take_saved = take_path.read_bytes()
        take_path.write_text('[{"id":"tampered","text":"bad"}]')

        class _FakeRuntime:
            workers, _preparations = {}, {}
            async def takeover(self, *args, **kwargs):
                pass
            async def close(self):
                pass

        app.runtime = _FakeRuntime()
        scheduled = []
        monkeypatch.setattr(app, '_task', lambda coro: (scheduled.append(coro), coro.close())[0])
        with pytest.raises(ValueError, match='display payload changed'):
            await app.dispatch('session.takeover', {'id': 'take'})
        assert take_row['ownership'] == {'status': 'blocked', 'reason': 'busy'}
        assert take_row['error'] == 'original error'
        assert not scheduled
        take_path.write_bytes(take_saved)
        res = await app.dispatch('session.takeover', {'id': 'take'})
        assert res['accepted'] is True
        assert not dict.__contains__(take_row, 'messages')

        voice_row = app._session('voice')
        voice_path = root(app.db) / (dict.get(voice_row, MARKER)['configuration']['$resource'] + '.json')
        voice_saved = voice_path.read_bytes()
        voice_path.unlink()
        scheduled.clear()
        with pytest.raises(FileNotFoundError):
            await app.voice_delegate('do it', 'cmd-v-stage10', session_id='voice')
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-v-stage10'").fetchone() is None
        assert dict.get(voice_row, 'status') == 'idle'
        assert not scheduled
        voice_path.write_bytes(voice_saved)
        reply = await app.voice_delegate('do it', 'cmd-v-stage10', session_id='voice')
        assert 'duplicate' not in reply and len(scheduled) == 1
    finally:
        await app.close()


async def test_corrupt_cold_body_fails_before_mutating_bundle_worktree_question_or_external_drain(tmp_path, monkeypatch):
    """Unreadable cold bodies must fail before mutating bundle.switch, worktree.handoff, question.answer, or external drain."""
    from amplifier_web.bundle_actions import perform as bundle_perform
    from amplifier_web.management import Management
    from amplifier_web.resource_files import root
    from amplifier_web.service import AppService

    class _FakeRuntime:
        workers, _preparations = {}, {}

        def __init__(self):
            self.sent = []

        async def send(self, session, text, input_id, emit):
            self.sent.append(input_id)

        async def close(self):
            pass

    runtime = _FakeRuntime()
    app = AppService(tmp_path / 'app', runtime=runtime, workspace=tmp_path)
    app.management = Management(app)
    try:
        for name in ('other', 'sw', 'wt', 'qa', 'ext'):
            row = app._new_session({})
            row.update(
                id=name,
                runtimeSessionId=name,
                status='idle',
                approvals=[],
                workers=[],
                messages=[{'id': f'{name}-{n}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': n,
                           'inputOrigin': 'ui'} for n in range(80)],
                execution={'nodes': [{'id': f'{name}-n-{i}', 'kind': 'tool', 'summary': 'z' * 500} for i in range(80)],
                           'turns': []},
                configuration={'plan': {'tools': [f'{name}-' + 't' * 20000]}},
            )
            app.state['sessions'].append(row)
        app.state['selectedSessionId'] = 'other'
        app._publish()
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)

        def _damage(row, field):
            meta = dict.get(row, MARKER)[field]
            path = root(app.db) / (meta['$resource'] + '.json')
            saved = path.read_bytes()
            path.write_text('[{"id":"tampered","text":"bad"}]')
            return path, saved

        # 1. bundle.switch must leave no configurationBusy / bundleChange on corrupt messages.
        sw_row = app._session('sw')
        assert not dict.__contains__(sw_row, 'messages')
        sw_path, sw_saved = _damage(sw_row, 'messages')
        with pytest.raises(ValueError, match='display payload changed'):
            await bundle_perform(app.management, 'bundle.switch', {'sessionId': 'sw', 'bundle': 'work'})
        assert dict.get(sw_row, 'configurationBusy') is None
        assert dict.get(sw_row, 'bundleChange') is None
        sw_path.write_bytes(sw_saved)
        assert app.management.configuration_idle(sw_row)

        # 2. worktree.handoff must leave no pending receipt / configurationBusy on corrupt configuration.
        wt_row = app._session('wt')
        assert not dict.__contains__(wt_row, 'configuration')
        wt_path, wt_saved = _damage(wt_row, 'configuration')
        launched = []
        monkeypatch.setattr(app.worktrees, 'launch', lambda record, session: launched.append(record['id']))
        with pytest.raises(ValueError, match='display payload changed'):
            await app.worktrees.handoff('worktree.handoff', {'sessionId': 'wt', 'expectedExecutionRevision': 0},
                                        'ui', 'cmd-wt-stage10')
        assert not dict.get(wt_row, 'configurationBusy')
        assert not app.worktrees.receipts('wt')
        assert not launched
        wt_path.write_bytes(wt_saved)

        # 3. question.answer must leave question pending at revision 1 on corrupt configuration.
        question = (await app.dispatch('question.create', {
            'sessionId': 'qa', 'prompt': 'Which report?', 'required': True,
            'dependency': 'Generate the chosen report',
            'options': [{'id': 'short', 'label': 'Summary'}, {'id': 'full', 'label': 'Full report'}],
        }))['result']
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)
        qa_row = app._session('qa')
        qa_path, qa_saved = _damage(qa_row, 'configuration')
        qa_args = {'sessionId': 'qa', 'id': question['id'], 'expectedRevision': 1, 'optionId': 'short'}
        with pytest.raises(ValueError, match='display payload changed'):
            await app.dispatch('question.answer', qa_args, command_id='answer-stage10')
        stored_q = app.questions.store.get('qa', question['id'])
        assert stored_q['status'] == 'pending' and stored_q['revision'] == 1
        assert dict.get(qa_row, 'status') == 'idle'
        assert app.db.execute("SELECT 1 FROM commands WHERE id='answer-stage10'").fetchone() is None
        assert not runtime.sent
        qa_path.write_bytes(qa_saved)
        answered = (await app.dispatch('question.answer', qa_args, command_id='answer-stage10'))['result']
        assert answered['status'] == 'answered'

        # 4. collaboration._prepare_external_drain must leave receipt queued when execution is missing.
        ext_row = app._session('ext')
        ext_row['messages'].append({
            'id': 'm-ext-1', 'role': 'user', 'text': 'hello ext',
            'inputId': 'peer-ext-1', 'recipientAgentId': 'agent-1',
        })
        ext_row['externalAgent'] = {'participation': 'single', 'status': 'idle', 'activeAgentId': 'agent-1'}
        app._publish_changes(sessions={'ext'})
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)
        ext_meta = dict.get(ext_row, MARKER)['execution']
        if ext_meta.get('executionProjection') == 3:
            from amplifier_web import execution_store
            execution_store.delete_session(app.db, 'ext')
            app.db.commit()
        else:
            (root(app.db) / (ext_meta['$resource'] + '.json')).unlink()
        receipt = {
            'commandAction': 'coordination.send',
            'requestId': 'peer-ext-1',
            'inputId': 'peer-ext-1',
            'delivery': 'queued',
            'target': {'sessionId': 'ext'},
        }
        app.collaboration.insert('peer-ext-1', 'fp-peer-ext-1', receipt)
        app.db.commit()
        monkeypatch.setattr(app.external_conversations, 'selected', lambda s, r=None: ({'id': 'agent-1'}, None, None))
        monkeypatch.setattr(app.external_conversations, 'guard', lambda *a, **kw: None)
        with pytest.raises((ValueError, FileNotFoundError)):
            app.collaboration._prepare_external_drain('ext', 'peer-ext-1', ext_row, receipt)
        saved_receipt = app.collaboration.receipt('peer-ext-1')
        assert saved_receipt['delivery'] == 'queued'
        assert 'admissionOrder' not in saved_receipt
    finally:
        await app.close()


async def test_corrupt_cold_body_fails_before_claiming_scheduled_run(tmp_path, monkeypatch):
    """Unreadable cold bodies on an existing-task schedule must fail before store.claim() advances nextDue."""
    from amplifier_web.resource_files import root
    from test_schedules import fixture, schedule

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        other = app._new_session({'title': 'Other'})
        app.state['sessions'].append(other)
        row = app._session(sid, hydrate=True)
        row['messages'] = [{'id': f's-{i}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': i,
                            'inputOrigin': 'ui'} for i in range(80)]
        row['configuration'] = {'plan': {'tools': ['sched-' + 't' * 20000]}}
        app.state['selectedSessionId'] = other['id']
        app._publish()

        created = await schedule(app, sid, now[0])
        due_before = app.schedules.store.get(sid, created['id'])['nextDue']
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)
        cold_row = app._session(sid)
        assert not dict.__contains__(cold_row, 'messages')
        path = root(app.db) / (dict.get(cold_row, MARKER)['messages']['$resource'] + '.json')
        saved = path.read_bytes()
        path.write_text('[{"id":"tampered","text":"bad"}]')

        now[0] = due_before + 1
        with pytest.raises(ValueError, match='display payload changed'):
            await app.schedules.tick()
        assert app.schedules.store.runs(sid, created['id']) == []
        assert app.schedules.store.get(sid, created['id'])['nextDue'] == due_before
        assert not runtime.inputs

        # Also verify with real Management.ensure_runtime (which deepcopies inside _run_due's try block).
        from amplifier_web.management import Management
        real_management = Management(app)
        app.management.ensure_runtime = real_management.ensure_runtime
        with pytest.raises(ValueError, match='display payload changed'):
            await app.schedules.tick()
        assert app.schedules.store.runs(sid, created['id']) == []
        assert app.schedules.store.get(sid, created['id'])['nextDue'] == due_before
        assert not runtime.inputs

        # Repairing the cold body lets the next tick claim and admit normally.
        path.write_bytes(saved)
        await app.schedules.tick()
        assert len(runtime.inputs) == 1
        runs = app.schedules.store.runs(sid, created['id'])
        assert len(runs) == 1 and runs[0]['phase'] == 'accepted'
    finally:
        await app.close()


async def test_corrupt_handoff_sender_cold_body_fails_one_schedule_without_stalling_others(tmp_path, monkeypatch):
    """Corrupt cold body on a schedule handoff sender must mark that schedule needs_review without aborting the tick."""
    from amplifier_web.resource_files import root
    from test_schedules import config, fixture, schedule

    app, runtime, now, sid = await fixture(tmp_path, monkeypatch)
    try:
        sender = app._new_session({'title': 'Handoff sender'})
        sender['messages'] = [{'id': f'hs-{i}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': i,
                               'inputOrigin': 'ui'} for i in range(80)]
        sender['configuration'] = {'plan': {'tools': ['sender-' + 't' * 20000]}}
        app.state['sessions'].append(sender)

        await app.dispatch('session.create', {'title': 'Healthy target'})
        healthy_sid = app._session()['id']
        await app.dispatch('task.create', {'sessionId': healthy_sid, 'expectedRevision': 0,
                                           'objective': 'Healthy scheduled task'}, command_id='task-healthy')
        app.state['selectedSessionId'] = healthy_sid
        app._publish()

        handoff_sched = await schedule(app, sid, now[0])
        stored = app.schedules.store.get(sid, handoff_sched['id'])
        stored['authorization'] = {'handoff': {'senderSessionId': sender['id'], 'requestId': 'req-1'}}
        app.schedules.store.put(stored)
        healthy_args = {'sessionId': healthy_sid, **config(now[0])}
        healthy_preview = (await app.dispatch('schedule.preview', healthy_args))['result']
        healthy_sched = (await app.dispatch(
            'schedule.create',
            {**healthy_args, 'expectedRevision': 0, 'previewHash': healthy_preview['previewHash']},
            command_id='create-healthy',
        ))['result']['schedule']

        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)
        cold_sender = app._session(sender['id'])
        assert not dict.__contains__(cold_sender, 'messages')
        path = root(app.db) / (dict.get(cold_sender, MARKER)['messages']['$resource'] + '.json')
        path.write_text('[{"id":"tampered","text":"bad"}]')

        now[0] = max(stored['nextDue'], app.schedules.store.get(healthy_sid, healthy_sched['id'])['nextDue']) + 1
        await app.schedules.tick()

        handoff_after = app.schedules.store.get(sid, handoff_sched['id'])
        assert handoff_after['status'] == 'needs_review'
        handoff_runs = app.schedules.store.runs(sid, handoff_sched['id'])
        assert len(handoff_runs) == 1 and handoff_runs[0]['phase'] == 'failed'

        healthy_runs = app.schedules.store.runs(healthy_sid, healthy_sched['id'])
        assert len(healthy_runs) == 1 and healthy_runs[0]['phase'] == 'accepted'
        assert any(s == healthy_sid for s, _ in runtime.inputs)
    finally:
        await app.close()


async def test_corrupt_cold_body_fails_before_mutating_worker_spawn(tmp_path, monkeypatch):
    """Unreadable cold configuration or execution must fail worker.spawn before mutating state or committing receipts."""
    from amplifier_web.resource_files import root
    from amplifier_web.service import AppError, AppService

    class _FakeRuntime:
        workers, _preparations = {}, {}

        def __init__(self):
            self.sent = []

        async def send(self, session, text, input_id, emit):
            self.sent.append(input_id)

        async def close(self):
            pass

    runtime = _FakeRuntime()
    app = AppService(tmp_path / 'app', runtime=runtime, workspace=tmp_path)
    try:
        for name in ('other', 'ws-cfg', 'ws-exec', 'ws-race', 'ws-missing', 'ws-pending'):
            row = app._new_session({})
            row.update(
                id=name,
                runtimeSessionId=name,
                status='idle',
                historyManaged=name != 'ws-pending',
                approvals=[],
                workers=[],
                messages=[{'id': f'{name}-{n}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': n,
                           'inputOrigin': 'ui'} for n in range(80)],
                execution={'nodes': [{'id': f'{name}-n-{i}', 'kind': 'tool', 'summary': 'z' * 500} for i in range(80)],
                           'turns': []},
                configuration={'plan': {'tools': [f'{name}-' + 't' * 20000]}},
            )
            if name == 'ws-pending':
                row['configurationPending'] = True
                row['fileAccessPending'] = True
            app.state['sessions'].append(row)
        app.state['selectedSessionId'] = 'other'
        app._publish()
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)

        scheduled = []

        async def fake_send(*a, **kw):
            scheduled.append(a)
            return {}

        monkeypatch.setattr(app, '_send', fake_send)
        monkeypatch.setattr(app, '_task', lambda coro: (scheduled.append(coro), coro.close())[0])

        # 1. Corrupt cold configuration on unbound caller: clean 409, zero mutations, same-ID retry works after repair.
        cfg_row = app._session('ws-cfg')
        assert not dict.__contains__(cfg_row, 'configuration')
        cfg_path = root(app.db) / (dict.get(cfg_row, MARKER)['configuration']['$resource'] + '.json')
        cfg_saved = cfg_path.read_bytes()
        cfg_path.write_text('{"tampered":true}')
        with pytest.raises(AppError, match='display payload changed') as exc_info:
            await app.dispatch('worker.spawn', {'sessionId': 'ws-cfg', 'instruction': 'Run check'}, command_id='cmd-ws-cfg')
        assert exc_info.value.status == 409
        assert dict.get(cfg_row, 'status') == 'idle'
        assert dict.get(cfg_row, 'historyManaged') is True
        assert len(cfg_row['messages']) == 80
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ws-cfg'").fetchone() is None
        assert not scheduled
        cfg_path.write_bytes(cfg_saved)
        res = await app.dispatch('worker.spawn', {'sessionId': 'ws-cfg', 'instruction': 'Run check'}, command_id='cmd-ws-cfg')
        assert res['accepted'] is True and len(scheduled) == 1
        assert len(cfg_row['messages']) == 81

        # 2. Missing/corrupt cold execution: fails before mutating messages, status, historyManaged, or receipts.
        exec_row = app._session('ws-exec')
        exec_meta = dict.get(exec_row, MARKER)['execution']
        scheduled.clear()
        if exec_meta.get('executionProjection') == 3:
            from amplifier_web import execution_store
            execution_store.delete_session(app.db, 'ws-exec')
            app.db.commit()
        else:
            (root(app.db) / (exec_meta['$resource'] + '.json')).write_text('{"tampered":true}')
        with pytest.raises(AppError) as exc_info:
            await app.dispatch('worker.spawn', {'sessionId': 'ws-exec', 'instruction': 'Run check'}, command_id='cmd-ws-exec')
        assert exc_info.value.status == 409
        assert dict.get(exec_row, 'status') == 'idle'
        assert dict.get(exec_row, 'historyManaged') is True
        assert len(exec_row['messages']) == 80
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ws-exec'").fetchone() is None
        assert not scheduled

        # 3. Post-ensure_loaded retirement race: exercises the under-lock hydrate=True guard directly.
        race_row = app._session('ws-race')
        race_path = root(app.db) / (dict.get(race_row, MARKER)['configuration']['$resource'] + '.json')
        race_saved = race_path.read_bytes()
        real_ensure = app.history.ensure_loaded

        async def retire_and_corrupt_after_ensure(sid, *, hydrate=False):
            await real_ensure(sid, hydrate=hydrate)
            if sid == 'ws-race':
                with monkeypatch.context() as ctx:
                    ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
                    app.cold_display.retire(force=True)
                race_path.write_text('{"tampered":true}')

        with monkeypatch.context() as ctx:
            ctx.setattr(app.history, 'ensure_loaded', retire_and_corrupt_after_ensure)
            with pytest.raises(AppError, match='display payload changed') as exc_info:
                await app.dispatch('worker.spawn', {'sessionId': 'ws-race', 'instruction': 'Run check'}, command_id='cmd-ws-race')
        assert exc_info.value.status == 409
        assert dict.get(race_row, 'status') == 'idle'
        assert dict.get(race_row, 'historyManaged') is True
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ws-race'").fetchone() is None
        assert not scheduled
        race_path.write_bytes(race_saved)

        # 4. Missing (unlinked) cold resource file returns user-safe 409 without leaking path; retry succeeds after restore.
        missing_row = app._session('ws-missing')
        missing_path = root(app.db) / (dict.get(missing_row, MARKER)['configuration']['$resource'] + '.json')
        missing_saved = missing_path.read_bytes()
        missing_path.unlink()
        with pytest.raises(AppError, match='could not be read') as exc_info:
            await app.dispatch('worker.spawn', {'sessionId': 'ws-missing', 'instruction': 'Run check'}, command_id='cmd-ws-missing')
        assert exc_info.value.status == 409
        assert str(tmp_path) not in str(exc_info.value)
        assert dict.get(missing_row, 'status') == 'idle'
        assert dict.get(missing_row, 'historyManaged') is True
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ws-missing'").fetchone() is None
        assert not scheduled
        missing_path.write_bytes(missing_saved)
        res = await app.dispatch('worker.spawn', {'sessionId': 'ws-missing', 'instruction': 'Run check'}, command_id='cmd-ws-missing')
        assert res['accepted'] is True and len(scheduled) == 1
        scheduled.clear()

        # 5. Retirement race with configurationPending=True: refresh_configuration validates under lock before claiming/clearing.
        pending_row = app._session('ws-pending')
        pending_path = root(app.db) / (dict.get(pending_row, MARKER)['configuration']['$resource'] + '.json')
        pending_saved = pending_path.read_bytes()

        async def retire_pending_after_ensure(sid, *, hydrate=False):
            await real_ensure(sid, hydrate=hydrate)
            if sid == 'ws-pending':
                with monkeypatch.context() as ctx:
                    ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
                    app.cold_display.retire(force=True)
                pending_path.unlink()

        with monkeypatch.context() as ctx:
            ctx.setattr(app.history, 'ensure_loaded', retire_pending_after_ensure)
            with pytest.raises(AppError, match='could not be read') as exc_info:
                await app.dispatch('worker.spawn', {'sessionId': 'ws-pending', 'instruction': 'Run check'}, command_id='cmd-ws-pending')
        assert exc_info.value.status == 409
        assert dict.get(pending_row, 'configurationPending') is True
        assert dict.get(pending_row, 'fileAccessPending') is True
        assert not dict.get(pending_row, 'configurationBusy')
        assert dict.get(pending_row, 'status') == 'idle'
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ws-pending'").fetchone() is None
        assert not scheduled
        pending_path.write_bytes(pending_saved)
    finally:
        await app.close()


async def test_corrupt_cold_body_fails_before_mutating_current_message_edit(tmp_path, monkeypatch):
    """Unreadable cold execution or historyActivity must fail message.edit(mode='current') before mutating or editing."""
    from amplifier_web.resource_files import root
    from amplifier_web.service import AppError, AppService

    class _FakeRuntime:
        workers, _preparations = {}, {}

        async def close(self):
            pass

    app = AppService(tmp_path / 'app', runtime=_FakeRuntime(), workspace=tmp_path)
    try:
        for name in ('other', 'ed-exec', 'ed-act', 'ed-missing', 'ed-race', 'ed-fork'):
            row = app._new_session({})
            row.update(
                id=name,
                runtimeSessionId=name,
                status='idle',
                historyManaged=True,
                approvals=[],
                workers=[],
                messages=[{'id': f'{name}-{n}', 'role': 'user', 'text': 'x' * 1000, 'createdAt': n,
                           'inputOrigin': 'ui'} for n in range(80)],
                execution={'nodes': [{'id': f'{name}-n-{i}', 'kind': 'tool', 'summary': 'z' * 500} for i in range(80)],
                           'turns': []},
                historyActivity={'turns': [{'id': f'{name}-t-{i}', 'summary': 'a' * 500} for i in range(80)]},
            )
            app.state['sessions'].append(row)
        app.state['selectedSessionId'] = 'other'
        app._publish()
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)

        edited = []

        async def fake_edit_current(payload):
            edited.append(payload)

        async def fake_send(*a, **kw):
            return {}

        monkeypatch.setattr(app, '_edit_current', fake_edit_current)

        # 1. Corrupt cold execution on current-mode edit (both unbound and bound web client): clean 409, no mutation.
        exec_row = app._session('ed-exec')
        exec_meta = dict.get(exec_row, MARKER)['execution']
        if exec_meta.get('executionProjection') == 3:
            from amplifier_web import execution_store
            execution_store.delete_session(app.db, 'ed-exec')
            app.db.commit()
        else:
            (root(app.db) / (exec_meta['$resource'] + '.json')).write_text('{"tampered":true}')

        edit_args = {'sessionId': 'ed-exec', 'messageId': 'ed-exec-0', 'text': 'Updated text', 'mode': 'current'}
        with pytest.raises(AppError) as exc_info:
            await app.dispatch('message.edit', edit_args, command_id='cmd-ed-exec')
        assert exc_info.value.status == 409
        assert not dict.get(exec_row, 'configurationBusy')
        assert dict.get(exec_row, 'historyEdit') is None
        assert dict.get(exec_row, 'historyManaged') is True
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ed-exec'").fetchone() is None
        assert not edited

        # Same check with a bound web client attached
        app.clients.attach('web-1')
        with app.clients.bind('web-1'):
            with pytest.raises(AppError) as exc_info:
                await app.dispatch('message.edit', edit_args, command_id='cmd-ed-exec-web')
            assert exc_info.value.status == 409
        assert not dict.get(exec_row, 'configurationBusy')
        assert dict.get(exec_row, 'historyEdit') is None
        assert not edited

        # 2. Corrupt cold historyActivity on current-mode edit: fails cleanly before mutation, succeeds on retry after repair.
        act_row = app._session('ed-act')
        assert not dict.__contains__(act_row, 'historyActivity')
        act_path = root(app.db) / (dict.get(act_row, MARKER)['historyActivity']['$resource'] + '.json')
        act_saved = act_path.read_bytes()
        act_path.write_text('{"tampered":true}')
        act_args = {'sessionId': 'ed-act', 'messageId': 'ed-act-0', 'text': 'Revised', 'mode': 'current'}
        with pytest.raises(AppError, match='display payload changed') as exc_info:
            await app.dispatch('message.edit', act_args, command_id='cmd-ed-act')
        assert exc_info.value.status == 409
        assert not dict.get(act_row, 'configurationBusy')
        assert dict.get(act_row, 'historyEdit') is None
        assert dict.get(act_row, 'historyManaged') is True
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ed-act'").fetchone() is None
        assert not edited

        act_path.write_bytes(act_saved)
        res = await app.dispatch('message.edit', act_args, command_id='cmd-ed-act')
        assert res['accepted'] is True and len(edited) == 1

        # 2b. Missing (unlinked) cold resource file on current-mode edit returns user-safe 409; retry succeeds after restore.
        edited.clear()
        missing_row = app._session('ed-missing')
        missing_path = root(app.db) / (dict.get(missing_row, MARKER)['historyActivity']['$resource'] + '.json')
        missing_saved = missing_path.read_bytes()
        missing_path.unlink()
        missing_args = {'sessionId': 'ed-missing', 'messageId': 'ed-missing-0', 'text': 'Revised', 'mode': 'current'}
        with pytest.raises(AppError, match='could not be read') as exc_info:
            await app.dispatch('message.edit', missing_args, command_id='cmd-ed-missing')
        assert exc_info.value.status == 409
        assert str(tmp_path) not in str(exc_info.value)
        assert not dict.get(missing_row, 'configurationBusy')
        assert dict.get(missing_row, 'historyEdit') is None
        assert dict.get(missing_row, 'historyManaged') is True
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ed-missing'").fetchone() is None
        assert not edited
        missing_path.write_bytes(missing_saved)
        res = await app.dispatch('message.edit', missing_args, command_id='cmd-ed-missing')
        assert res['accepted'] is True and len(edited) == 1

        # 3. Post-ensure_loaded race on current-mode edit exercises the under-lock hydrate=True guard directly.
        race_row = app._session('ed-race')
        race_path = root(app.db) / (dict.get(race_row, MARKER)['historyActivity']['$resource'] + '.json')
        race_saved = race_path.read_bytes()
        real_ensure = app.history.ensure_loaded
        edited.clear()

        async def retire_and_corrupt_after_ensure(sid, *, hydrate=False):
            await real_ensure(sid, hydrate=hydrate)
            if sid == 'ed-race':
                with monkeypatch.context() as ctx:
                    ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
                    app.cold_display.retire(force=True)
                race_path.write_text('{"tampered":true}')

        with monkeypatch.context() as ctx:
            ctx.setattr(app.history, 'ensure_loaded', retire_and_corrupt_after_ensure)
            with pytest.raises(AppError, match='display payload changed') as exc_info:
                await app.dispatch(
                    'message.edit',
                    {'sessionId': 'ed-race', 'messageId': 'ed-race-0', 'text': 'Race edit', 'mode': 'current'},
                    command_id='cmd-ed-race',
                )
        assert exc_info.value.status == 409
        assert not dict.get(race_row, 'configurationBusy')
        assert dict.get(race_row, 'historyEdit') is None
        assert dict.get(race_row, 'historyManaged') is True
        assert not edited
        race_path.write_bytes(race_saved)

        # 4. Fork-mode edit with corrupt cold execution also fails cleanly (409) without inserting a forked chat.
        fork_row = app._session('ed-fork')
        fork_meta = dict.get(fork_row, MARKER)['execution']
        if fork_meta.get('executionProjection') == 3:
            from amplifier_web import execution_store
            execution_store.delete_session(app.db, 'ed-fork')
            app.db.commit()
        else:
            (root(app.db) / (fork_meta['$resource'] + '.json')).write_text('{"tampered":true}')
        sessions_before = [s['id'] for s in app.state['sessions']]
        monkeypatch.setattr(app, '_send', fake_send)
        with pytest.raises(AppError) as exc_info:
            await app.dispatch(
                'message.edit',
                {'sessionId': 'ed-fork', 'messageId': 'ed-fork-0', 'text': 'Forked text', 'mode': 'fork'},
                command_id='cmd-ed-fork',
            )
        assert exc_info.value.status == 409
        assert [s['id'] for s in app.state['sessions']] == sessions_before
        assert app.db.execute("SELECT 1 FROM commands WHERE id='cmd-ed-fork'").fetchone() is None
    finally:
        await app.close()


async def test_capacity_admission_v3_fast_path_skips_materialize_and_preserves_exact_parity(tmp_path, monkeypatch):
    """capacity.admission() on SQLite v3 WorkingExecution skips full materialize and matches usage_snapshot()."""
    from amplifier_web import capacity

    app = AppService(tmp_path / 'app', workspace=tmp_path)
    try:
        sid = 'cap-v3'
        row = app._new_session({'title': 'Capacity v3'})
        tree = _make_v3_tree(sid, num_nodes=140, num_retired=140)
        # Cross-session retired receipt (different sessionId than root) to test covering-index lookup.
        tree['retiredUsageNodes'].append({
            'id': 'retired-child-call',
            'kind': 'llm',
            'sessionId': 'child-sess-99',
            'rootSessionId': sid,
            'phase': 'completed',
            'endedAt': 100.0,
            'revision': 2,
            'usage': {'inputTokens': 5, 'outputTokens': 5, 'totalTokens': 10},
        })
        # Active llm in nodes superseded by a completed higher-revision counterpart in retiredUsageNodes.
        tree['nodes'].append({
            'id': 'superseded-by-retired',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'running',
            'revision': 1,
            'admittedAt': 10.0,
        })
        tree['retiredUsageNodes'].append({
            'id': 'superseded-by-retired',
            'kind': 'llm',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'completed',
            'endedAt': 20.0,
            'revision': 2,
        })
        # Active llm in retiredUsageNodes superseded by a completed higher-revision counterpart in nodes.
        tree['nodes'].append({
            'id': 'superseded-by-node',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'completed',
            'endedAt': 25.0,
            'revision': 3,
        })
        tree['retiredUsageNodes'].append({
            'id': 'superseded-by-node',
            'kind': 'llm',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'running',
            'revision': 1,
        })
        # Genuinely in-flight root llm call.
        tree['nodes'].append({
            'id': 'still-live-root',
            'kind': 'llm',
            'turnId': 'turn-0',
            'sessionId': sid,
            'rootSessionId': sid,
            'phase': 'running',
            'revision': 1,
            'admittedAt': 30.0,
        })
        row.update(id=sid, runtimeSessionId=sid, status='idle', execution=tree)
        del tree
        app.state['sessions'].append(row)
        app._publish_changes(sessions={sid})
        # Force retire into cold v3 SQLite and clear any resident dict.
        other = app._new_session({'title': 'Other'})
        app.state['sessions'].append(other)
        app.state['selectedSessionId'] = other['id']
        app._publish()
        with monkeypatch.context() as ctx:
            ctx.setattr(app.cold_display, 'RECENT_LIMIT', 0)
            app.cold_display.retire(force=True)

        session = app._session(sid)
        assert not dict.__contains__(session, 'execution')
        assert dict.get(session, MARKER)['execution']['executionProjection'] == 3

        # 1. Fresh admission & duplicate checks must never call execution_store.materialize().
        with monkeypatch.context() as guard:
            guard.setattr(
                execution_store,
                'materialize',
                lambda *_a, **_kw: pytest.fail('capacity.admission unexpectedly materialized full execution'),
            )
            # Duplicate in SQLite nodes -> refused.
            dup_node = await capacity.admission(app, sid, {'call': {
                'id': 'tool-0', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert dup_node['allowed'] is False and dup_node['state'] == 'paused'

            # Duplicate in cross-session SQLite retiredUsageNodes -> refused.
            dup_ret = await capacity.admission(app, sid, {'call': {
                'id': 'retired-child-call', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert dup_ret['allowed'] is False and dup_ret['state'] == 'paused'

            # Fresh call -> admitted, inFlightCalls == 1 (only still-live-root; both superseded pairs excluded).
            ok = await capacity.admission(app, sid, {'call': {
                'id': 'fresh-call-1', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert ok['allowed'] is True and ok['inFlightCalls'] == 1
            assert not dict.__contains__(session, 'execution')
            assert getattr(session, '_working_execution', None) is not None

            # Re-submitting fresh-call-1 (now in resident overlay) -> refused without materialize.
            dup_overlay = await capacity.admission(app, sid, {'call': {
                'id': 'fresh-call-1', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert dup_overlay['allowed'] is False and dup_overlay['state'] == 'paused'

            # Second fresh call sees both still-live-root and fresh-call-1 in-flight.
            ok2 = await capacity.admission(app, sid, {'call': {
                'id': 'fresh-call-2', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert ok2['allowed'] is True and ok2['inFlightCalls'] == 2

            # Deleted overlay row is not treated as duplicate.
            owner = execution_working_set.working(session)
            admitted_row = owner.record('nodes', '["tool-1"]')
            assert admitted_row is not None
            owner.current['nodes'] = [r for r in owner.current['nodes'] if r.get('id') != 'tool-1']
            is_dup_deleted, _ = owner.admission_check(session, 'tool-1', need_usage_metrics=False)
            assert is_dup_deleted is False
            owner.current['nodes'].append(admitted_row)
            del admitted_row

            # Policy enabled: duplicate ID STILL refuses without materialize.
            monkeypatch.setattr(capacity, 'saved_policy', lambda *_a, **_kw: {
                'revision': 3, 'enabled': True, 'maxTotalTokens': 10**9, 'maxCostUsd': None,
                'warningFraction': 0.8, 'unknownPolicy': 'allow', 'includeEstimatedCost': True,
            })
            dup_enabled = await capacity.admission(app, sid, {'call': {
                'id': 'retired-child-call', 'kind': 'llm', 'phase': 'running',
                'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
            }})
            assert dup_enabled['allowed'] is False and dup_enabled['budgetRevision'] == 3

        # 2. Policy enabled + non-duplicate falls back cleanly and evaluates full metrics.
        ok_enabled = await capacity.admission(app, sid, {'call': {
            'id': 'fresh-call-enabled', 'kind': 'llm', 'phase': 'running',
            'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
        }})
        assert ok_enabled['allowed'] is True and ok_enabled['budgetRevision'] == 3

        # 3. Un-admitted live child llm authorized only by an inactive historical worker falls back cleanly.
        monkeypatch.setattr(capacity, 'saved_policy', lambda *_a, **_kw: {
            'revision': 0, 'enabled': False, 'maxTotalTokens': None, 'maxCostUsd': None,
            'warningFraction': 0.8, 'unknownPolicy': 'pause', 'includeEstimatedCost': False,
        })
        owner = execution_working_set.working(session)
        owner.current['nodes'].append({
            'id': 'hist-worker-1', 'kind': 'worker', 'turnId': 'turn-0',
            'sessionId': 'child-hist-1', 'rootSessionId': sid, 'phase': 'completed', 'endedAt': 50.0,
        })
        app._publish_changes(sessions={sid})
        owner = execution_working_set.working(session)
        owner.current['nodes'].append({
            'id': 'unadmitted-child-live', 'kind': 'llm', 'turnId': 'turn-0',
            'sessionId': 'child-hist-1', 'rootSessionId': sid, 'phase': 'running', 'revision': 1,
        })
        assert owner.admission_check(session, 'probe-child-fallback', need_usage_metrics=False) is None
        res_fallback = await capacity.admission(app, sid, {'call': {
            'id': 'probe-child-fallback', 'kind': 'llm', 'phase': 'running',
            'sessionId': sid, 'rootSessionId': sid, 'turnId': 'turn-0',
        }})
        expected_u = capacity.usage_snapshot(session, admission_only=True)
        # inFlightCalls before probe-child-fallback was ingested = total live now minus 1
        assert res_fallback['allowed'] is True
        assert res_fallback['inFlightCalls'] == capacity.evaluate({'enabled': False}, expected_u)['inFlightCalls'] - 1

        # 4. Stale expected_generation still raises ValueError identically to execution_snapshot().
        owner = execution_working_set.working(session)
        owner._expected_generation = 999999
        with pytest.raises(ValueError, match='changed during selection'):
            owner.admission_check(session, 'fresh-gen-check', need_usage_metrics=False)
    finally:
        await app.close()


def test_native_activity_v3_short_circuit_skips_rollup_when_aggregate_usage_present(monkeypatch):
    """v3 native_activity skips read_native_activity_nodes() when aggregateUsage is already present."""
    from amplifier_web.execution import rollup

    sid = 'sess-na-short'
    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)
    tree = _make_v3_tree(sid, num_nodes=140, num_retired=140)
    tree['aggregateUsage'] = rollup([r for r in tree['nodes'] if r.get('kind') == 'llm'])
    ref = execution_store.import_tree(db, (sid,), tree)
    db.commit()

    session = ColdRecord(
        {
            'id': sid,
            'messages': [{'id': 'web-msg-0', 'nativeIndex': 0, 'role': 'user', 'text': 'hi'}],
            MARKER: {'execution': copy.deepcopy(ref)},
        },
        db=db,
    )
    activity = {
        'nodes': [{'id': 'native-tool', 'kind': 'tool', 'turnId': 'native-turn', 'phase': 'completed'}],
        'turns': [{
            'id': 'native-turn', 'nativeHistory': True, 'nativeIndex': 0,
            'anchorMessageId': 'native-only', 'phase': 'completed',
        }],
        'diagnostics': ['shadowed-short'],
    }
    expected = {
        'id': sid,
        'execution': execution_working_set.snapshot(session),
        'messages': copy.deepcopy(session['messages']),
    }
    native_activity.apply_activity(expected, activity)

    owner = execution_working_set.working(session)
    with monkeypatch.context() as guard:
        guard.setattr(
            execution_store,
            'materialize',
            lambda *_a, **_kw: pytest.fail('v3 short-circuit unexpectedly called materialize'),
        )
        guard.setattr(
            execution_store,
            'read_native_activity_nodes',
            lambda *_a, **_kw: pytest.fail('v3 short-circuit unexpectedly called read_native_activity_nodes'),
        )
        native_activity.apply_activity(session, activity, append=False)
        assert not dict.__contains__(session, 'execution')
        assert getattr(session, '_working_execution', None) is owner
        assert session['historyActivity'] == expected['historyActivity']
        assert owner.current['aggregateUsage'] == expected['execution']['aggregateUsage']

        # append=True skips even scanning execution_rows for nativeHistory nodes.
        seen_check_nodes = []
        orig_has_nh = execution_store.has_native_history_nodes

        def spy_has_nh(*args, **kwargs):
            seen_check_nodes.append(kwargs.get('check_nodes', True))
            return orig_has_nh(*args, **kwargs)

        guard.setattr(execution_store, 'has_native_history_nodes', spy_has_nh)
        native_activity.apply_activity(session, activity, append=True)
        assert seen_check_nodes == [False]

    # Stored truthy non-boolean nativeHistory node ([1]) still forces full fallback on append=False.
    tree_nh = _make_v3_tree('sess-na-short-nh', num_nodes=20, num_retired=10)
    tree_nh['nodes'].append({'id': 'nh-list', 'kind': 'tool', 'turnId': 'turn-0', 'phase': 'completed', 'nativeHistory': [1]})
    tree_nh['aggregateUsage'] = rollup([r for r in tree_nh['nodes'] if r.get('kind') == 'llm'])
    ref_nh = execution_store.import_tree(db, ('sess-na-short-nh',), tree_nh)
    db.commit()
    sess_nh = ColdRecord({'id': 'sess-na-short-nh', 'messages': [], MARKER: {'execution': copy.deepcopy(ref_nh)}}, db=db)
    exp_nh = {'id': 'sess-na-short-nh', 'execution': execution_working_set.snapshot(sess_nh), 'messages': []}
    native_activity.apply_activity(exp_nh, {'nodes': [], 'turns': []}, append=False)
    native_activity.apply_activity(sess_nh, {'nodes': [], 'turns': []}, append=False)
    assert execution_working_set.snapshot(sess_nh) == exp_nh['execution']
    assert not any(r.get('id') == 'nh-list' for r in execution_working_set.snapshot(sess_nh)['nodes'])

    # Oversized execution_meta.fields still enforces ReadBudget on both append=False and append=True.
    big_tree = {**tree, 'oversizedField': 'x' * (4 * 1024 * 1024)}
    big_ref = execution_store.import_tree(db, ('sess-na-short-big',), big_tree)
    big_gen = execution_store.current_generation(db, big_ref, owner=('sess-na-short-big',))
    db.commit()
    for append_flag in (False, True):
        big_sess = ColdRecord(
            {'id': 'sess-na-short-big', 'messages': [], MARKER: {'execution': copy.deepcopy(big_ref)}},
            db=db,
        )
        big_sess._sqlite_generation = big_gen
        with pytest.raises(ValueError, match='byte budget'):
            native_activity.apply_activity(big_sess, {'nodes': [], 'turns': []}, append=append_flag)
    db.close()


def test_stage11_review_edge_cases_projected_aggregate_oversized_counterpart_and_falsy_sid():
    """Verify B1 (dropped-llm aggregate recompute), B2 (oversized counterpart), B3 (falsy sid), and LIVE subset."""
    from amplifier_web import capacity, execution, session_projection

    # Invariant: capacity.LIVE must remain a subset of execution.LIVE_PHASES for active=1 partial index soundness.
    assert capacity.LIVE <= execution.LIVE_PHASES

    db = sqlite3.connect(':memory:')
    execution_store.initialize(db)

    # B1a: stored_execution() dropping a nativeHistory LLM node recomputes aggregateUsage cleanly.
    sid_b1a = 'sess-b1-nh'
    nh_node = {
        'id': 'nh-llm-1', 'kind': 'llm', 'turnId': 'turn-0', 'sessionId': sid_b1a, 'rootSessionId': sid_b1a,
        'phase': 'completed', 'nativeHistory': True, 'endedAt': 10.0,
        'usage': {'inputTokens': 123, 'outputTokens': 0, 'totalTokens': 123},
    }
    raw_tree = {
        'nodes': [nh_node],
        'turns': [{'id': 'turn-0', 'phase': 'completed', 'anchorMessageId': None}],
        'retiredUsageNodes': [],
        'aggregateUsage': execution.rollup([nh_node]),
    }
    assert raw_tree['aggregateUsage']['inputTokens'] == 123
    projected = session_projection.stored_execution(raw_tree)
    assert projected['nodes'] == []
    assert projected['aggregateUsage']['inputTokens'] == 0
    ref_b1a = execution_store.import_tree(db, (sid_b1a,), projected)
    db.commit()
    for append_flag in (False, True):
        sess = ColdRecord({'id': sid_b1a, 'messages': [], MARKER: {'execution': copy.deepcopy(ref_b1a)}}, db=db)
        native_activity.apply_activity(sess, {'nodes': [], 'turns': []}, append=append_flag)
        assert execution_working_set.snapshot(sess)['aggregateUsage']['inputTokens'] == 0

    # B1b: WorkingExecution.stage() dropping a liveObservation LLM node without producerId also updates stored aggregateUsage.
    sid_b1b = 'sess-b1-obs'
    base_tree = _make_v3_tree(sid_b1b, num_nodes=5, num_retired=5)
    base_tree['aggregateUsage'] = execution.rollup([r for r in base_tree['nodes'] if r.get('kind') == 'llm'])
    base_tokens = base_tree['aggregateUsage']['inputTokens']
    ref_b1b = execution_store.import_tree(db, (sid_b1b,), base_tree)
    db.commit()
    sess_obs = ColdRecord({'id': sid_b1b, 'messages': [], MARKER: {'execution': copy.deepcopy(ref_b1b)}}, db=db)
    owner_obs = execution_working_set.working(sess_obs)
    unqualified_llm = {
        'id': 'obs-llm-noproducer', 'kind': 'llm', 'turnId': 'turn-0', 'sessionId': sid_b1b, 'rootSessionId': sid_b1b,
        'phase': 'running', 'liveObservation': True,
        'usage': {'inputTokens': 500, 'outputTokens': 0, 'totalTokens': 500},
    }
    owner_obs.current['nodes'].append(unqualified_llm)
    owner_obs.current['aggregateUsage'] = execution.rollup(
        [r for r in base_tree['nodes'] if r.get('kind') == 'llm'] + [unqualified_llm]
    )
    assert owner_obs.current['aggregateUsage']['inputTokens'] == base_tokens + 500
    staged_ref = owner_obs.stage()
    db.commit()
    reloaded = ColdRecord({'id': sid_b1b, 'messages': [], MARKER: {'execution': copy.deepcopy(staged_ref)}}, db=db)
    native_activity.apply_activity(reloaded, {'nodes': [], 'turns': []}, append=False)
    assert execution_working_set.snapshot(reloaded)['aggregateUsage']['inputTokens'] == base_tokens

    # B2: Oversized (4.2 MB) inactive higher-revision retired counterpart must not raise byte-budget error under _expected_generation.
    sid_b2 = 'sess-b2-big'
    tree_b2 = {
        'nodes': [{
            'id': 'call-big', 'kind': 'llm', 'turnId': 't0', 'sessionId': sid_b2, 'rootSessionId': sid_b2,
            'phase': 'running', 'revision': 1, 'admittedAt': 1.0,
        }],
        'turns': [{'id': 't0', 'phase': 'running', 'anchorMessageId': None}],
        'retiredUsageNodes': [{
            'id': 'call-big', 'kind': 'llm', 'sessionId': sid_b2, 'rootSessionId': sid_b2,
            'phase': 'completed', 'endedAt': 2.0, 'revision': 2, 'blob': 'x' * 4_200_000,
        }],
    }
    ref_b2 = execution_store.import_tree(db, (sid_b2,), tree_b2)
    gen_b2 = execution_store.current_generation(db, ref_b2, owner=(sid_b2,))
    db.commit()
    sess_b2 = ColdRecord({'id': sid_b2, 'messages': [], MARKER: {'execution': copy.deepcopy(ref_b2)}}, db=db)
    sess_b2._sqlite_generation = gen_b2
    owner_b2 = execution_working_set.working(sess_b2)
    dup_b2, inf_b2 = owner_b2.admission_check(sess_b2, 'new-call', need_usage_metrics=False)
    assert dup_b2 is False and inf_b2 == []

    # B3: Falsy sessionId ('' or None) on a live admitted llm node falls back (returns None) so usage_snapshot() counts it.
    for idx, bad_sid in enumerate(('', None)):
        sid_b3 = f'sess-b3-{idx}'
        tree_b3 = {
            'nodes': [{
                'id': f'call-falsy-{idx}', 'kind': 'llm', 'turnId': 't0',
                'sessionId': bad_sid, 'rootSessionId': sid_b3,
                'phase': 'running', 'revision': 1, 'admittedAt': 1.0,
            }],
            'turns': [{'id': 't0', 'phase': 'running', 'anchorMessageId': None}],
            'retiredUsageNodes': [],
        }
        ref_b3 = execution_store.import_tree(db, (sid_b3,), tree_b3)
        db.commit()
        sess_b3 = ColdRecord({'id': sid_b3, 'messages': [], MARKER: {'execution': copy.deepcopy(ref_b3)}}, db=db)
        owner_b3 = execution_working_set.working(sess_b3)
        assert owner_b3.admission_check(sess_b3, 'next-call', need_usage_metrics=False) is None
        u_b3 = capacity.usage_snapshot(sess_b3, admission_only=True)
        assert capacity.evaluate({'enabled': False}, u_b3)['inFlightCalls'] == 1
    db.close()
