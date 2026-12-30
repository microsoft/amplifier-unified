"""Regression tests for library-level chats.search and sessionless recall status/refresh."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest

from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppError, AppService
from amplifier_web.workspace_work_effects import SAFE_ACTIONS
from test_service import Runtime


async def _add_workspace(app: AppService, path: Path, name: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    result = await app.dispatch('workspace.add', {'path': str(path), 'name': name})
    ws = next(row for row in app.state['workspaces'] if row['path'] == str(path))
    assert result['accepted'] is True
    return ws['id']


async def _make_chat(
    app: AppService,
    *,
    title: str,
    text: str,
    workspace_id: str | None = None,
    extra_messages: list[tuple[str, str]] | None = None,
) -> tuple[str, list[str]]:
    if workspace_id is not None:
        await app.dispatch('workspace.select', {'id': workspace_id})
    await app.dispatch('session.create', {'title': title})
    row = app._session()
    msg_ids = []
    msg = app._message(row, 'user', text, 'text', inputOrigin='ui')
    msg_ids.append(msg['id'])
    for role, body in (extra_messages or ()):
        extra = app._message(row, role, body, 'text', inputOrigin='ui')
        msg_ids.append(extra['id'])
    app._publish()
    return row['id'], msg_ids


def _finish_discovery(app: AppService):
    # These apps never start the background reader that clears its startup flag.
    app.state['sharedHistory']['loading'] = False


async def _refresh_without_session(app: AppService):
    _finish_discovery(app)
    res = await app.dispatch('recall.refresh', {})
    assert res['accepted'] is True
    if app.recall.task is not None:
        await app.recall.task
    status = await app.dispatch('recall.status', {})
    assert status['accepted'] is True
    assert status['result']['status'] == 'ready'
    return status['result']


def test_chats_search_and_recall_policies_registered():
    assert 'chats.search' in ACTION_DEFINITIONS
    assert ACTION_POLICIES.get('chats.search', {}).get('access') == 'peer_read'
    # recall.status and recall.refresh must NOT bypass Collaboration.route via peer_read
    assert 'recall.status' not in ACTION_POLICIES
    assert 'recall.refresh' not in ACTION_POLICIES
    assert 'chats.search' in SAFE_ACTIONS
    assert 'sessionId' not in ACTION_DEFINITIONS['chats.search'][1]['required']
    assert ACTION_DEFINITIONS['recall.status'][1]['required'] == []
    assert ACTION_DEFINITIONS['recall.refresh'][1]['required'] == []


async def test_chats_search_title_content_both_with_snippet_and_message_id(tmp_path):
    ws_a = tmp_path / 'alpha'
    ws_a.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        title_only_id, _ = await _make_chat(
            app,
            title='Zephyr architecture notes',
            text='Ordinary discussion about server queues.',
        )
        content_only_id, content_msgs = await _make_chat(
            app,
            title='Weekly sync',
            text='We decided to migrate the cache to zephyr storage next sprint.',
            extra_messages=[('assistant', 'Confirmed the zephyr rollout timeline.')],
        )
        both_id, both_msgs = await _make_chat(
            app,
            title='Zephyr migration checklist',
            text='Verify zephyr backup integrity before cutover.',
        )
        unrelated_id, _ = await _make_chat(
            app,
            title='Unrelated planning',
            text='Nothing matching here.',
        )

        # Ensure library-level recall refresh + status work without sessionId
        await _refresh_without_session(app)

        # Clear selection so no active sessionId is needed
        app.state['selectedSessionId'] = None

        response = await app.dispatch('chats.search', {'query': 'zephyr', 'scope': 'all'})
        assert response['accepted'] is True
        result = response['result']
        assert result['query'] == 'zephyr'
        assert result['scope'] == 'all'
        assert result['total'] == 3
        items = {item['sessionId']: item for item in result['items']}
        assert set(items) == {title_only_id, content_only_id, both_id}
        assert unrelated_id not in items

        # matchKind semantics
        assert items[title_only_id]['matchKind'] == 'title'
        assert items[title_only_id]['snippet'] == ''
        assert items[title_only_id]['messageId'] is None

        assert items[content_only_id]['matchKind'] == 'content'
        assert isinstance(items[content_only_id]['snippet'], str)
        assert 'zephyr' in items[content_only_id]['snippet'].lower()
        assert '<' not in items[content_only_id]['snippet']
        assert items[content_only_id]['messageId'] in content_msgs

        assert items[both_id]['matchKind'] == 'both'
        assert isinstance(items[both_id]['snippet'], str)
        assert 'zephyr' in items[both_id]['snippet'].lower()
        assert items[both_id]['messageId'] in both_msgs

        # Workspace identity is included on every hit
        for item in result['items']:
            assert item['workspacePath'] == str(ws_a)
            assert item['workspaceId']
            assert item['workspaceName']

        # Ranking places 'both' first, then 'title', then 'content'
        assert [item['matchKind'] for item in result['items']] == ['both', 'title', 'content']

        # Complete coverage metadata after full refresh
        coverage = result['coverage']
        assert coverage['complete'] is True
        assert coverage['indexedSessions'] == 4
        assert coverage['totalSessions'] == 4
        assert coverage['unindexedSessions'] == 0
        assert coverage['indexingInProgress'] is False
        assert coverage['notice'] is None

        # Passive guarantee: no chat selected and no runtime calls made
        assert app.state['selectedSessionId'] is None
        assert app.runtime.sent == []
    finally:
        await app.close()


async def test_workspace_vs_all_isolation_and_internal_exclusion(tmp_path):
    ws_a = tmp_path / 'workspace-a'
    ws_b = tmp_path / 'workspace-b'
    ws_unregistered = tmp_path / 'unregistered'
    ws_a.mkdir()
    ws_b.mkdir()
    ws_unregistered.mkdir()

    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'Beta')

        chat_a, _ = await _make_chat(app, title='Cobalt alpha', text='Shared cobalt token in alpha.', workspace_id=ws_a_id)
        chat_b, _ = await _make_chat(app, title='Cobalt beta', text='Shared cobalt token in beta.', workspace_id=ws_b_id)

        # Inject a worker session, an internal session, and an out-of-registry session
        worker_session = {
            'id': 'worker-cobalt-1',
            'parentId': chat_a,
            'nativeParentId': chat_a,
            'sessionKind': 'worker',
            'workspace': str(ws_a),
            'workspaceId': ws_a_id,
            'title': 'Cobalt worker child',
            'messages': [{'id': 'm-worker', 'role': 'user', 'text': 'Cobalt secret worker message', 'at': 1}],
            'status': 'idle',
            'createdAt': 1,
            'updatedAt': 1,
        }
        internal_session = {
            'id': 'internal-cobalt-1',
            'sessionKind': 'internal',
            'workspace': str(ws_a),
            'workspaceId': ws_a_id,
            'title': 'Cobalt internal job',
            'messages': [{'id': 'm-internal', 'role': 'user', 'text': 'Cobalt internal payload', 'at': 1}],
            'status': 'idle',
            'createdAt': 1,
            'updatedAt': 1,
        }
        unregistered_session = {
            'id': 'unreg-cobalt-1',
            'sessionKind': 'root',
            'workspace': str(ws_unregistered),
            'workspaceId': 'missing-ws',
            'title': 'Cobalt unregistered',
            'messages': [{'id': 'm-unreg', 'role': 'user', 'text': 'Cobalt unregistered payload', 'at': 1}],
            'status': 'idle',
            'createdAt': 1,
            'updatedAt': 1,
        }
        app.state['sessions'].extend([worker_session, internal_session, unregistered_session])
        app._publish()
        # Index directly into recall store as well to prove search filters FTS hits
        app.recall.store.replace(
            {'id': worker_session['id'], 'title': worker_session['title'], 'workspace': worker_session['workspace']},
            'sig-worker', 'rev-worker', worker_session['messages'],
        )
        app.recall.store.replace(
            {'id': internal_session['id'], 'title': internal_session['title'], 'workspace': internal_session['workspace']},
            'sig-int', 'rev-int', internal_session['messages'],
        )
        app.recall.store.replace(
            {'id': unregistered_session['id'], 'title': unregistered_session['title'], 'workspace': unregistered_session['workspace']},
            'sig-unreg', 'rev-unreg', unregistered_session['messages'],
        )

        await _refresh_without_session(app)

        # Workspace-scoped search for workspace A returns ONLY chat_a
        await app.dispatch('workspace.select', {'id': ws_a_id})
        res_a = (await app.dispatch('chats.search', {'query': 'cobalt', 'scope': 'workspace'}))['result']
        assert [row['sessionId'] for row in res_a['items']] == [chat_a]
        assert res_a['workspaceId'] == ws_a_id
        assert res_a['coverage']['totalSessions'] == 1
        assert res_a['coverage']['indexedSessions'] == 1

        # Explicit workspaceId selects workspace B without mutating selectedWorkspaceId
        res_b = (await app.dispatch('chats.search', {'query': 'cobalt', 'scope': 'workspace', 'workspaceId': ws_b_id}))['result']
        assert [row['sessionId'] for row in res_b['items']] == [chat_b]
        assert res_b['workspaceId'] == ws_b_id
        assert app.state['selectedWorkspaceId'] == ws_a_id

        # All-workspaces search returns chat_a and chat_b, never worker/internal/unregistered
        res_all = (await app.dispatch('chats.search', {'query': 'cobalt', 'scope': 'all'}))['result']
        returned_ids = {row['sessionId'] for row in res_all['items']}
        assert returned_ids == {chat_a, chat_b}
        assert 'worker-cobalt-1' not in returned_ids
        assert 'internal-cobalt-1' not in returned_ids
        assert 'unreg-cobalt-1' not in returned_ids
    finally:
        await app.close()


async def test_partial_and_cold_index_coverage_honesty(tmp_path):
    ws = tmp_path / 'cold-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        title_hit, _ = await _make_chat(app, title='Obsidian roadmap', text='General notes.')
        content_hit, _ = await _make_chat(app, title='Operations log', text='Found obsidian crystal in storage.')

        # 1. Cold index (never refreshed): title match returned, content match absent, coverage explicitly incomplete
        cold = (await app.dispatch('chats.search', {'query': 'obsidian', 'scope': 'all'}))['result']
        assert [item['sessionId'] for item in cold['items']] == [title_hit]
        assert cold['items'][0]['matchKind'] == 'title'
        cov_cold = cold['coverage']
        assert cov_cold['complete'] is False
        assert cov_cold['indexedSessions'] == 0
        assert cov_cold['totalSessions'] == 2
        assert cov_cold['unindexedSessions'] == 2
        assert cov_cold['indexingInProgress'] is False
        assert isinstance(cov_cold['notice'], str) and 'Refresh the index' in cov_cold['notice']

        # 2. Partial index: index only title_hit with its real current signature (content_hit still unindexed)
        from amplifier_recall.store import digest
        from amplifier_web.recall import source_signature
        row_title = app._session(title_hit)
        title_sig = digest([source_signature(row_title), app.recall.metadata_rows(title_hit)])
        app.recall.store.replace(
            {'id': title_hit, 'title': row_title['title'], 'workspace': row_title['workspace']},
            title_sig, 'rev-1', row_title['messages'],
        )
        partial = (await app.dispatch('chats.search', {'query': 'obsidian', 'scope': 'all'}))['result']
        assert [item['sessionId'] for item in partial['items']] == [title_hit]
        cov_partial = partial['coverage']
        assert cov_partial['complete'] is False
        assert cov_partial['indexedSessions'] == 1
        assert cov_partial['totalSessions'] == 2
        assert cov_partial['unindexedSessions'] == 1
        assert isinstance(cov_partial['notice'], str) and 'refresh the index' in cov_partial['notice']

        # 3. Indexing in progress state is reflected honestly
        app.recall.state['status'] = 'indexing'
        in_progress = (await app.dispatch('chats.search', {'query': 'obsidian', 'scope': 'all'}))['result']
        assert in_progress['coverage']['complete'] is False
        assert in_progress['coverage']['indexingInProgress'] is True
        assert isinstance(in_progress['coverage']['notice'], str) and 'in progress' in in_progress['coverage']['notice'].lower()

        # 4. Full refresh completes coverage and surfaces content_hit
        await _refresh_without_session(app)
        warm = (await app.dispatch('chats.search', {'query': 'obsidian', 'scope': 'all'}))['result']
        assert {item['sessionId'] for item in warm['items']} == {title_hit, content_hit}
        assert warm['coverage']['complete'] is True
        assert warm['coverage']['indexedSessions'] == 2
        assert warm['coverage']['unindexedSessions'] == 0
        assert warm['coverage']['notice'] is None
    finally:
        await app.close()


async def test_no_session_id_and_app_control_agent_parity(tmp_path):
    ws_a = tmp_path / 'agent-a'
    ws_b = tmp_path / 'agent-b'
    ws_a.mkdir()
    ws_b.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'AgentBeta')

        caller_id, _ = await _make_chat(app, title='Caller chat', text='Starting agent check.', workspace_id=ws_a_id)
        peer_a, _ = await _make_chat(app, title='Peer A', text='Found amethyst calibration value.', workspace_id=ws_a_id)
        peer_b, _ = await _make_chat(app, title='Peer B', text='Found amethyst reference in beta.', workspace_id=ws_b_id)

        # Agent can invoke recall.refresh and recall.status via app_bridge without passing sessionId
        refreshed = await app.app_bridge('dispatch', {'action': 'recall.refresh', 'args': {}}, caller_id)
        assert refreshed['accepted'] is True
        if app.recall.task is not None:
            await app.recall.task
        status = await app.app_bridge('dispatch', {'action': 'recall.status', 'args': {}}, caller_id)
        assert status['accepted'] is True
        assert status['result']['status'] == 'ready'

        # Agent can invoke chats.search via app_bridge (app_control dispatch path)
        # Default scope='workspace' isolates to caller's workspace (ws_a)
        agent_ws = await app.app_bridge('dispatch', {'action': 'chats.search', 'args': {'query': 'amethyst'}}, caller_id)
        assert agent_ws['accepted'] is True
        assert [row['sessionId'] for row in agent_ws['result']['items']] == [peer_a]
        assert agent_ws['result']['workspaceId'] == ws_a_id

        # Agent cannot specify another workspaceId under scope='workspace'
        with pytest.raises(AppError, match='outside the calling conversation workspace') as exc_info:
            await app.app_bridge(
                'dispatch',
                {'action': 'chats.search', 'args': {'query': 'amethyst', 'scope': 'workspace', 'workspaceId': ws_b_id}},
                caller_id,
            )
        assert exc_info.value.status == 403

        # Agent with explicit scope='all' sees registered own-history across workspaces
        agent_all = await app.app_bridge(
            'dispatch',
            {'action': 'chats.search', 'args': {'query': 'amethyst', 'scope': 'all'}},
            caller_id,
        )
        assert {row['sessionId'] for row in agent_all['result']['items']} == {peer_a, peer_b}

        # Direct agent dispatch without caller_session_id is rejected (no unauthenticated agent bypass)
        with pytest.raises(AppError, match='calling conversation') as unauth_exc:
            await app.dispatch('chats.search', {'query': 'amethyst', 'scope': 'all'}, origin='agent')
        assert unauth_exc.value.status == 403

        # UI library search with zero selected chats and zero open sessions works
        app.state['selectedSessionId'] = None
        ui_res = await app.dispatch('chats.search', {'query': 'amethyst', 'scope': 'all'})
        assert {row['sessionId'] for row in ui_res['result']['items']} == {peer_a, peer_b}
    finally:
        await app.close()


async def test_sessionless_recall_status_and_refresh_on_empty_library(tmp_path):
    ws = tmp_path / 'empty-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        # Remove any default session so there are zero chats open
        app.state['sessions'].clear()
        app.state['selectedSessionId'] = None
        app._publish()

        status = await app.dispatch('recall.status', {})
        assert status['accepted'] is True
        assert status['result']['status'] in {'not_checked', 'ready'}

        refresh = await app.dispatch('recall.refresh', {})
        assert refresh['accepted'] is True
        if app.recall.task is not None:
            await app.recall.task

        after = await app.dispatch('recall.status', {})
        assert after['result']['status'] == 'ready'

        # An empty list is not complete while saved conversations are still loading.
        cold = await app.dispatch('chats.search', {'query': 'anything', 'scope': 'all'})
        assert cold['result']['coverage']['complete'] is False

        # Library search on empty library returns empty items and complete=True
        _finish_discovery(app)
        empty_search = await app.dispatch('chats.search', {'query': 'anything', 'scope': 'all'})
        assert empty_search['result']['items'] == []
        assert empty_search['result']['total'] == 0
        assert empty_search['result']['coverage']['complete'] is True
        assert empty_search['result']['coverage']['totalSessions'] == 0
    finally:
        await app.close()


async def test_negative_controls_validation_and_archived_filtering(tmp_path):
    ws = tmp_path / 'neg-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        active_id, _ = await _make_chat(app, title='Active quartz chat', text='Quartz active body.')
        archived_id, _ = await _make_chat(app, title='Archived quartz chat', text='Quartz archived body.')
        await app.dispatch('session.archive', {'id': archived_id})
        await _refresh_without_session(app)

        # Default (archive='active') excludes archived chats
        active_only = (await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'all'}))['result']
        assert [row['sessionId'] for row in active_only['items']] == [active_id]
        assert active_only['archive'] == 'active'
        assert active_only['items'][0]['archived'] is False

        # archive='archived' returns only archived chats
        archived_only = (await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'all', 'archive': 'archived'}))['result']
        assert [row['sessionId'] for row in archived_only['items']] == [archived_id]
        assert archived_only['items'][0]['archived'] is True

        # archive='all' and includeArchived=True both return active + archived
        both_a = (await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'all', 'archive': 'all'}))['result']
        both_b = (await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'all', 'includeArchived': True}))['result']
        assert {row['sessionId'] for row in both_a['items']} == {active_id, archived_id}
        assert {row['sessionId'] for row in both_b['items']} == {active_id, archived_id}

        # Negative controls: empty / whitespace / oversized queries
        for bad_query in ('', '   ', '\t\n', 'x' * 501):
            with pytest.raises(AppError):
                await app.dispatch('chats.search', {'query': bad_query})

        # Negative controls: invalid scope
        with pytest.raises(AppError):
            await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'invalid'})

        # Negative controls: workspaceId combined with scope='all'
        ws_id = app.state['workspaces'][0]['id']
        with pytest.raises(AppError, match='workspaceId cannot be combined'):
            await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'all', 'workspaceId': ws_id})

        # Negative controls: nonexistent workspaceId
        with pytest.raises(AppError) as missing_ws:
            await app.dispatch('chats.search', {'query': 'quartz', 'scope': 'workspace', 'workspaceId': 'does-not-exist'})
        assert missing_ws.value.status == 400

        # Negative controls: conflicting archive + includeArchived
        with pytest.raises(AppError, match='Conflicting'):
            await app.dispatch('chats.search', {'query': 'quartz', 'archive': 'active', 'includeArchived': True})

        # Negative controls: unknown additional property rejected by schema
        with pytest.raises(AppError):
            await app.dispatch('chats.search', {'query': 'quartz', 'unknownField': 1})

        # Negative controls: invalid limit/offset
        with pytest.raises(AppError):
            await app.dispatch('chats.search', {'query': 'quartz', 'limit': 0})
        with pytest.raises(AppError):
            await app.dispatch('chats.search', {'query': 'quartz', 'limit': 51})
        with pytest.raises(AppError):
            await app.dispatch('chats.search', {'query': 'quartz', 'offset': -1})

        # Negative controls: punctuation-only query does not crash FTS5
        punct = (await app.dispatch('chats.search', {'query': '???', 'scope': 'all'}))['result']
        assert punct['items'] == []
    finally:
        await app.close()


async def test_chats_search_pagination_and_deterministic_ordering(tmp_path):
    ws = tmp_path / 'page-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        ids = []
        for idx in range(5):
            sid, _ = await _make_chat(app, title=f'Topaz thread {idx}', text=f'Topaz detail {idx}.')
            ids.append(sid)
        await _refresh_without_session(app)

        p1 = (await app.dispatch('chats.search', {'query': 'topaz', 'scope': 'all', 'offset': 0, 'limit': 2}))['result']
        p2 = (await app.dispatch('chats.search', {'query': 'topaz', 'scope': 'all', 'offset': 2, 'limit': 2}))['result']
        p3 = (await app.dispatch('chats.search', {'query': 'topaz', 'scope': 'all', 'offset': 4, 'limit': 2}))['result']

        assert p1['total'] == 5 and len(p1['items']) == 2 and p1['nextOffset'] == 2
        assert p2['total'] == 5 and len(p2['items']) == 2 and p2['nextOffset'] == 4
        assert p3['total'] == 5 and len(p3['items']) == 1 and p3['nextOffset'] is None

        # Combined pagination
        combined = [row['sessionId'] for row in (*p1['items'], *p2['items'], *p3['items'])]
        assert len(combined) == 5
        assert set(combined) == set(ids)
    finally:
        await app.close()


async def test_recall_status_and_refresh_with_invalid_session_id_still_rejected(tmp_path):
    ws = tmp_path / 'invalid-sid-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        with pytest.raises(AppError):
            await app.dispatch('recall.status', {'sessionId': 'nonexistent-session-id'})
        with pytest.raises(AppError):
            await app.dispatch('recall.refresh', {'sessionId': 'nonexistent-session-id'})
    finally:
        await app.close()


async def test_chats_search_plain_text_snippet_and_deleted_chat_excluded(tmp_path):
    ws = tmp_path / 'snippet-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        keep_id, _ = await _make_chat(
            app,
            title='Notes',
            text='Check   the\n\nmultiline   beryl\tartifact   carefully.',
        )
        drop_id, _ = await _make_chat(
            app,
            title='Temporary',
            text='Another beryl entry that will be deleted.',
        )
        await _refresh_without_session(app)

        # Delete drop_id using the real session.delete action
        deleted = await app.dispatch('session.delete', {'id': drop_id})
        assert deleted['accepted'] is True

        res = (await app.dispatch('chats.search', {'query': 'beryl', 'scope': 'all'}))['result']
        assert [row['sessionId'] for row in res['items']] == [keep_id]
        snippet = res['items'][0]['snippet']
        assert snippet is not None
        assert '\n' not in snippet and '\t' not in snippet and '  ' not in snippet
        assert 'beryl' in snippet.lower()
    finally:
        await app.close()


async def test_recall_status_and_refresh_agent_auth_guards(tmp_path):
    ws = tmp_path / 'auth-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        sid_a, _ = await _make_chat(app, title='Agent A', text='Alpha notes.')
        sid_b, _ = await _make_chat(app, title='Agent B', text='Beta notes.')

        # Unauthenticated agent calls (no caller_session_id) must fail closed with 403
        for act in ('recall.status', 'recall.refresh'):
            with pytest.raises(AppError) as exc_unauth:
                await app.dispatch(act, {}, origin='agent', caller_session_id=None)
            assert exc_unauth.value.status == 403

            # Forged target sessionId != caller_session_id must fail closed with 403
            with pytest.raises(AppError) as exc_forged:
                await app.dispatch(act, {'sessionId': sid_b}, origin='agent', caller_session_id=sid_a)
            assert exc_forged.value.status == 403

            # Valid same-caller agent call succeeds
            ok = await app.dispatch(act, {'sessionId': sid_a}, origin='agent', caller_session_id=sid_a)
            assert ok['accepted'] is True
            if act == 'recall.refresh' and app.recall.task is not None:
                await app.recall.task

            # Valid sessionless UI call succeeds
            app.state['selectedSessionId'] = None
            ui_ok = await app.dispatch(act, {}, origin='ui')
            assert ui_ok['accepted'] is True
            if act == 'recall.refresh' and app.recall.task is not None:
                await app.recall.task
    finally:
        await app.close()


async def test_chats_search_prevents_toctou_leak_when_session_moves_during_fts(tmp_path, monkeypatch):
    ws_a = tmp_path / 'toctou-a'
    ws_b = tmp_path / 'toctou-b'
    ws_a.mkdir()
    ws_b.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'ToctouBeta')

        moving_id, _ = await _make_chat(
            app,
            title='Notes',
            text='Rare garnet token inside moving conversation.',
            workspace_id=ws_a_id,
        )
        caller_id, _ = await _make_chat(
            app,
            title='Caller',
            text='Caller chat in workspace A.',
            workspace_id=ws_a_id,
        )
        await _refresh_without_session(app)
        await app.dispatch('workspace.select', {'id': ws_a_id})

        original_search = app.recall.store.search
        loop = asyncio.get_running_loop()
        moved_event = None

        def _move_on_main_loop(done_evt):
            row = next(s for s in app.state['sessions'] if s['id'] == moving_id)
            row['workspace'] = str(ws_b)
            row['workspaceId'] = ws_b_id
            app._publish()
            done_evt.set()

        import threading
        moved = False

        def search_while_moving(query, allowed, offset=0, limit=20):
            nonlocal moved
            result = original_search(query, allowed, offset, limit)
            if not moved:
                moved = True
                done_evt = threading.Event()
                loop.call_soon_threadsafe(_move_on_main_loop, done_evt)
                assert done_evt.wait(timeout=5)
            return result

        monkeypatch.setattr(app.recall.store, 'search', search_while_moving)

        # UI workspace-scoped search must NOT leak the moved session
        res = (await app.dispatch('chats.search', {'query': 'garnet', 'scope': 'workspace', 'workspaceId': ws_a_id}))['result']
        assert moved is True
        assert res['items'] == []
        assert res['total'] == 0

        # Agent workspace-scoped search also enforces post-FTS isolation
        row = next(s for s in app.state['sessions'] if s['id'] == moving_id)
        row['workspace'] = str(ws_a)
        row['workspaceId'] = ws_a_id
        app._publish()
        moved = False

        agent_res = await app.app_bridge(
            'dispatch',
            {'action': 'chats.search', 'args': {'query': 'garnet', 'scope': 'workspace'}},
            caller_id,
        )
        assert moved is True
        assert agent_res['result']['items'] == []
        assert agent_res['result']['total'] == 0
    finally:
        await app.close()


async def test_chats_search_discloses_stale_messages_and_post_restart_unchecked_index(tmp_path):
    ws = tmp_path / 'freshness-ws'
    ws.mkdir()
    app_dir = tmp_path / 'app'
    app = AppService(app_dir, workspace=ws, runtime=Runtime())
    try:
        sid_1, _ = await _make_chat(app, title='First chat', text='Initial indexed content.')
        sid_2, _ = await _make_chat(app, title='Second chat', text='Another indexed conversation.')
        await _refresh_without_session(app)

        # Baseline: fresh & complete
        fresh = (await app.dispatch('chats.search', {'query': 'emerald', 'scope': 'all'}))['result']
        assert fresh['items'] == []
        assert fresh['coverage']['complete'] is True
        assert fresh['coverage']['notice'] is None

        # (a) Append a new unindexed message to an already-indexed chat
        row = app._session(sid_1)
        app._message(row, 'user', 'Brand new unindexed emerald keyword', 'text', inputOrigin='ui')
        app._publish()

        stale = (await app.dispatch('chats.search', {'query': 'emerald', 'scope': 'all'}))['result']
        assert stale['items'] == []
        assert stale['coverage']['complete'] is False
        assert stale['coverage']['indexedSessions'] == 1
        assert stale['coverage']['totalSessions'] == 2
        assert stale['coverage']['unindexedSessions'] == 1
        assert isinstance(stale['coverage']['notice'], str) and 'Refresh the index' in stale['coverage']['notice']
    finally:
        await app.close()

    # (b) Restart AppService: recall.state['status'] resets to 'not_checked'
    app2 = AppService(app_dir, workspace=ws, runtime=Runtime())
    try:
        assert app2.recall.state['status'] == 'not_checked'
        restarted = (await app2.dispatch('chats.search', {'query': 'emerald', 'scope': 'all'}))['result']
        assert restarted['items'] == []
        assert restarted['coverage']['complete'] is False
        assert isinstance(restarted['coverage']['notice'], str) and 'Refresh the index' in restarted['coverage']['notice']

        # Even when all stored signatures match after restart, unchecked status must still disclose
        await _refresh_without_session(app2)
    finally:
        await app2.close()

    # (c) Clean restart when all sessions were already indexed before shutdown (no new edits):
    # recall.state['status'] == 'not_checked' must still disclose unverified post-restart state
    app3 = AppService(app_dir, workspace=ws, runtime=Runtime())
    try:
        assert app3.recall.state['status'] == 'not_checked'
        restarted_clean = (await app3.dispatch('chats.search', {'query': 'emerald', 'scope': 'all'}))['result']
        assert [row['sessionId'] for row in restarted_clean['items']] == [sid_1]
        assert restarted_clean['coverage']['complete'] is False
        assert restarted_clean['coverage']['status'] == 'not_checked'
        assert isinstance(restarted_clean['coverage']['notice'], str)
        assert 'Refresh the index' in restarted_clean['coverage']['notice']

        # Refreshing restores complete=True
        await _refresh_without_session(app3)
        verified = (await app3.dispatch('chats.search', {'query': 'emerald', 'scope': 'all'}))['result']
        assert [row['sessionId'] for row in verified['items']] == [sid_1]
        assert verified['coverage']['complete'] is True
        assert verified['coverage']['notice'] is None
    finally:
        await app3.close()


async def test_chats_search_does_not_admit_or_decode_dormant_owners(tmp_path, monkeypatch):
    ws = tmp_path / 'dormant-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        sid_keep, _ = await _make_chat(app, title='Active chat', text='Active body.')
        sid_dormant, _ = await _make_chat(app, title='Dormant jasper', text='Dormant jasper message.')
        await _refresh_without_session(app)

        # Evict sid_dormant from in-memory resident sessions so it is dormant in directory
        app._save()
        app.state['sessions'] = [row for row in app.state['sessions'] if row['id'] == sid_keep]
        app.state['selectedSessionId'] = sid_keep
        before = [row['id'] for row in app.state['sessions']]

        monkeypatch.setattr(app, '_admit_session', lambda *a, **kw: pytest.fail('chats.search admitted a dormant owner'))
        monkeypatch.setattr(app.directory, 'decode', lambda *a, **kw: pytest.fail('chats.search decoded a dormant owner'))

        res = (await app.dispatch('chats.search', {'query': 'jasper', 'scope': 'all'}))['result']
        assert [row['sessionId'] for row in res['items']] == [sid_dormant]
        assert res['items'][0]['matchKind'] == 'both'
        assert res['coverage']['complete'] is True
        assert [row['id'] for row in app.state['sessions']] == before
    finally:
        await app.close()


ITEM_KEYS = {
    'sessionId', 'title', 'workspacePath', 'workspaceId', 'workspaceName', 'workspaceLabel',
    'matchKind', 'snippet', 'messageId', 'messageRole', 'matchedAt', 'sourceRevision',
    'archived', 'updatedAt', 'createdAt', 'agentSummary',
}


def _client_payload(query, ws_id, ws_path, **overrides):
    return {
        'query': query, 'scope': 'workspace', 'workspace': ws_path, 'workspaceId': ws_id,
        'includeArchived': False, 'includeChildren': False, 'offset': 0, 'limit': 20, **overrides,
    }


def _evict(app, keep_id):
    app._save()
    app.state['sessions'] = [row for row in app.state['sessions'] if row['id'] == keep_id]
    app.state['selectedSessionId'] = keep_id


async def test_exact_client_payload_returns_contracted_item_fields(tmp_path):
    ws = tmp_path / 'contract-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        ws_id = app.state['workspaces'][0]['id']
        content_id, message_ids = await _make_chat(
            app, title='Notes', text='Opening line.',
            extra_messages=[('assistant', 'The onyx value is stored.')],
        )
        title_id, _ = await _make_chat(app, title='Onyx title only', text='Nothing relevant.')
        created = next(m for m in app._session(content_id)['messages'] if m['id'] == message_ids[1])['createdAt']
        await _refresh_without_session(app)

        response = await app.dispatch('chats.search', _client_payload('onyx', ws_id, str(ws)))
        items = {item['sessionId']: item for item in response['result']['items']}
        assert set(items) == {content_id, title_id}
        for item in items.values():
            assert set(item) == ITEM_KEYS
            assert item['workspacePath'] == str(ws)
            assert item['workspaceId'] == ws_id
            assert isinstance(item['workspaceName'], str) and isinstance(item['workspaceLabel'], str)
            assert isinstance(item['snippet'], str)
            assert isinstance(item['updatedAt'], float)

        content = items[content_id]
        assert content['messageRole'] == 'assistant'
        assert content['matchedAt'] == created
        assert 'onyx' in content['snippet']
        title = items[title_id]
        assert title['snippet'] == ''
        assert title['messageRole'] is None and title['matchedAt'] is None and title['messageId'] is None

        # A zero activity time is reported as unknown, not the epoch.
        app._session(title_id).update(recentActivityAt=0, navigationActivityAt=0)
        app._publish()
        again = await app.dispatch('chats.search', _client_payload('onyx title', ws_id, str(ws)))
        assert again['result']['items'][0]['updatedAt'] is None
    finally:
        await app.close()


async def test_message_times_backfill_once_and_follow_source_removal(tmp_path):
    ws = tmp_path / 'times-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        sid, _ = await _make_chat(app, title='Notes', text='Peridot reading.')
        await _refresh_without_session(app)
        # An index written before times were kept is read once more.
        with app.recall.store.lock, app.recall.store.db:
            app.recall.store.db.execute('DELETE FROM recall_message_times')
        assert (await _refresh_without_session(app))['updated'] == 1
        assert (await _refresh_without_session(app))['updated'] == 0
        hit = (await app.dispatch('chats.search', {'query': 'peridot'}))['result']['items'][0]
        assert isinstance(hit['matchedAt'], float)

        app.recall.store.delete_sources([sid])
        assert app.recall.store.db.execute('SELECT COUNT(*) FROM recall_message_times').fetchone()[0] == 0
    finally:
        await app.close()


async def test_include_children_and_workspace_argument_guards(tmp_path):
    ws_a = tmp_path / 'child-a'
    ws_b = tmp_path / 'child-b'
    ws_a.mkdir()
    ws_b.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'ChildBeta')
        parent, _ = await _make_chat(app, title='Citrine parent', text='Parent body.', workspace_id=ws_a_id)

        def child(identity, kind, path, workspace_id):
            return {
                'id': identity, 'parentId': parent, 'nativeParentId': parent, 'sessionKind': kind,
                'workspace': str(path), 'workspaceId': workspace_id, 'title': f'Citrine {identity}',
                'messages': [], 'status': 'idle', 'createdAt': 1, 'updatedAt': 1,
            }

        app.state['sessions'].extend([
            child('citrine-worker', 'worker', ws_a, ws_a_id),
            child('citrine-internal', 'internal', ws_a, ws_a_id),
            child('citrine-elsewhere', 'worker', ws_b, ws_b_id),
        ])
        app._publish()

        async def ids(**args):
            result = (await app.dispatch('chats.search', _client_payload('citrine', ws_a_id, str(ws_a), **args)))['result']
            return {item['sessionId'] for item in result['items']}

        assert await ids() == {parent}
        assert await ids(includeChildren=True) == {parent, 'citrine-worker'}

        agent = await app.app_bridge(
            'dispatch', {'action': 'chats.search', 'args': {'query': 'citrine', 'includeChildren': True}}, parent)
        assert {item['sessionId'] for item in agent['result']['items']} == {parent, 'citrine-worker'}

        # Path alone resolves through the registry.
        by_path = (await app.dispatch('chats.search', {'query': 'citrine', 'workspace': str(ws_a)}))['result']
        assert by_path['workspaceId'] == ws_a_id
        assert [item['sessionId'] for item in by_path['items']] == [parent]

        rejected = (
            {'workspace': str(ws_b), 'workspaceId': ws_a_id},
            {'workspace': str(tmp_path / 'unregistered'), 'workspaceId': ws_a_id},
            {'workspace': str(tmp_path / 'unregistered')},
            {'workspace': ''},
            {'workspaceId': 'does-not-exist'},
            {'workspace': str(ws_a), 'scope': 'all'},
        )
        for args in rejected:
            with pytest.raises(AppError) as error:
                await app.dispatch('chats.search', {'query': 'citrine', **args})
            assert error.value.status == 400, args

        with pytest.raises(AppError) as forbidden:
            await app.app_bridge(
                'dispatch', {'action': 'chats.search', 'args': {'query': 'citrine', 'workspace': str(ws_b)}}, parent)
        assert forbidden.value.status == 403
    finally:
        await app.close()


async def test_truncated_or_failed_message_scan_and_loading_are_incomplete(tmp_path, monkeypatch):
    from amplifier_web import chat_search

    ws = tmp_path / 'scan-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        await _make_chat(app, title='Heavy', text='Spinel one.',
                         extra_messages=[('assistant', f'Spinel {n}.') for n in range(5)])
        await _make_chat(app, title='Other', text='Unrelated.')
        await _refresh_without_session(app)

        async def search(**args):
            return (await app.dispatch('chats.search', {'query': 'spinel', 'scope': 'all', **args}))['result']

        assert (await search())['coverage']['complete'] is True

        original = app.recall.store.search
        limits = []

        def record(query, allowed, offset=0, limit=20):
            limits.append(limit)
            return original(query, allowed, offset, limit)

        monkeypatch.setattr(app.recall.store, 'search', record)
        await search(offset=100_000, limit=50)
        assert limits and set(limits) == {chat_search.FTS_PAGE_SIZE} and chat_search.FTS_PAGE_SIZE <= 200

        monkeypatch.setattr(chat_search, 'FTS_PAGE_SIZE', 2)
        monkeypatch.setattr(chat_search, 'MAX_FTS_ROWS', 4)
        capped = (await search())['coverage']
        assert capped['complete'] is False
        assert 'some results may be missing' in capped['notice']

        def fail(*args, **kwargs):
            raise ValueError('index unavailable')

        monkeypatch.setattr(app.recall.store, 'search', fail)
        failed = (await search())['coverage']
        assert failed['complete'] is False
        assert 'partial' in failed['notice']

        monkeypatch.setattr(app.recall.store, 'search', original)
        monkeypatch.undo()
        app.state.setdefault('sharedHistory', {}).update(loading=True)
        loading = (await search())['coverage']
        assert loading['complete'] is False
        assert 'still loading' in loading['notice']
    finally:
        await app.close()


async def test_dormant_change_during_refresh_is_stale_and_suppressed(tmp_path, monkeypatch):
    import threading

    ws = tmp_path / 'window-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        changed_id, _ = await _make_chat(app, title='Notes', text='Old tourmaline reading.')
        keep_id, _ = await _make_chat(app, title='Keep', text='Unrelated.')
        loop = asyncio.get_running_loop()
        original = app.recall.store.replace
        appended = []

        def replace_then_change(session, signature, revision, rows):
            count = original(session, signature, revision, rows)
            if session['id'] == changed_id and not appended:
                done = threading.Event()

                def change():
                    app._message(app._session(changed_id), 'user', 'Superseding reading.', 'text', inputOrigin='ui')
                    app._publish()
                    appended.append(True)
                    done.set()

                loop.call_soon_threadsafe(change)
                assert done.wait(timeout=5)
            return count

        monkeypatch.setattr(app.recall.store, 'replace', replace_then_change)
        status = await _refresh_without_session(app)
        assert appended and status['startedAt'] <= status['checkedAt']
        _evict(app, keep_id)

        result = (await app.dispatch('chats.search', {'query': 'tourmaline', 'scope': 'all'}))['result']
        assert result['items'] == []
        assert result['coverage']['complete'] is False
        assert result['coverage']['unindexedSessions'] == 1
        assert 'changed since' in result['coverage']['notice']
    finally:
        await app.close()


async def test_passive_recall_status_and_refresh_never_admit_dormant_owners(tmp_path, monkeypatch):
    ws = tmp_path / 'passive-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        dormant, _ = await _make_chat(app, title='Dormant', text='Dormant body.')
        keep, _ = await _make_chat(app, title='Keep', text='Active body.')
        _evict(app, keep)
        monkeypatch.setattr(app, '_admit_session', lambda *a, **kw: pytest.fail('recall admitted a dormant owner'))

        for action in ('recall.status', 'recall.refresh'):
            assert (await app.dispatch(action, {'sessionId': dormant}))['accepted'] is True
            agent = await app.dispatch(action, {'sessionId': dormant}, origin='agent', caller_session_id=dormant)
            assert agent['accepted'] is True
            if app.recall.task is not None:
                await app.recall.task
        assert [row['id'] for row in app.state['sessions']] == [keep]
    finally:
        await app.close()


async def test_agent_recall_progress_hides_errors_outside_its_history(tmp_path, monkeypatch):
    ws_a = tmp_path / 'errors-a'
    ws_b = tmp_path / 'errors-b'
    ws_a.mkdir()
    ws_b.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'ErrorsBeta')
        caller, _ = await _make_chat(app, title='Caller', text='Caller.', workspace_id=ws_a_id)
        own, _ = await _make_chat(app, title='Own', text='Own.', workspace_id=ws_a_id)
        other, _ = await _make_chat(app, title='Other', text='Other.', workspace_id=ws_b_id)
        for identity, kind in (('hidden-internal', 'internal'), ('hidden-worker', 'worker')):
            app.state['sessions'].append({
                'id': identity, 'sessionKind': kind, 'workspace': str(ws_a), 'workspaceId': ws_a_id,
                'title': identity, 'messages': [], 'status': 'idle', 'createdAt': 1, 'updatedAt': 1,
            })
        app._publish()

        broken = {own, other, 'hidden-internal', 'hidden-worker'}
        original = app.recall.source

        def source(identity):
            if identity in broken:
                raise ValueError('unreadable')
            return original(identity)

        monkeypatch.setattr(app.recall, 'source', source)

        refreshed = await app.app_bridge('dispatch', {'action': 'recall.refresh', 'args': {}}, caller)
        await app.recall.task
        status = await app.app_bridge('dispatch', {'action': 'recall.status', 'args': {}}, caller)
        waited = await app.app_bridge('dispatch', {'action': 'recall.wait', 'args': {'waitMs': 0}}, caller)
        searched = await app.app_bridge('dispatch', {'action': 'recall.search', 'args': {'query': 'own'}}, caller)
        ui = (await app.dispatch('recall.status', {}))['result']
        assert {row['sessionId'] for row in ui['errors']} == broken

        for response in (status, waited):
            assert [row['sessionId'] for row in response['result']['errors']] == [own]
            assert response['result']['errorCount'] == 1
        assert [row['sessionId'] for row in searched['result']['coverage']['errors']] == [own]
        for response in (refreshed, status, waited, searched):
            # The bridge's separate app snapshot is not the recall result.
            text = str(response['result'])
            assert not any(identity in text for identity in ('hidden-internal', 'hidden-worker', other))
    finally:
        await app.close()


async def test_bridge_passive_recall_never_admits_a_dormant_caller(tmp_path, monkeypatch):
    ws = tmp_path / 'bridge-passive-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        dormant, _ = await _make_chat(app, title='Dormant', text='Dormant body.')
        keep, _ = await _make_chat(app, title='Keep', text='Active body.')
        _evict(app, keep)
        monkeypatch.setattr(app, '_admit_session', lambda *a, **kw: pytest.fail('bridge recall admitted a dormant owner'))

        # The real Work guard runs: refresh is not a safe Work action.
        for action in ('recall.status', 'recall.refresh'):
            for args in ({}, {'sessionId': dormant}):
                response = await app.app_bridge('dispatch', {'action': action, 'args': args}, dormant)
                assert response['accepted'] is True
                assert 'state' not in response
                if app.recall.task is not None:
                    await app.recall.task
            with pytest.raises(AppError) as forged:
                await app.app_bridge('dispatch', {'action': action, 'args': {'sessionId': keep}}, dormant)
            assert forged.value.status in {403, 409}
        assert [row['id'] for row in app.state['sessions']] == [keep]
    finally:
        await app.close()


async def test_failed_dormant_index_never_reappears_as_fresh(tmp_path, monkeypatch):
    ws = tmp_path / 'failed-index-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        broken_id, _ = await _make_chat(app, title='Notes', text='Old tourmaline reading.')
        keep_id, _ = await _make_chat(app, title='Keep', text='Unrelated.')
        await _refresh_without_session(app)
        app._message(app._session(broken_id), 'user', 'Superseding peridot reading.', 'text', inputOrigin='ui')
        app._publish()
        _evict(app, keep_id)

        original = app.recall.source

        def source(identity):
            if identity == broken_id:
                raise ValueError('unreadable')
            return original(identity)

        async def refresh():
            await app.dispatch('recall.refresh', {})
            await app.recall.task
            return app.recall.state['status']

        async def assert_suppressed():
            result = (await app.dispatch('chats.search', {'query': 'tourmaline', 'scope': 'all'}))['result']
            assert result['items'] == []
            assert result['coverage']['complete'] is False
            assert result['coverage']['unindexedSessions'] == 1
            assert 'did not finish' in result['coverage']['notice']

        monkeypatch.setattr(app.recall, 'source', source)
        assert await refresh() == 'partial'
        await assert_suppressed()

        # A later pass that stops before reaching the source proves nothing.
        def stop():
            raise RuntimeError('stopped')

        with monkeypatch.context() as patch:
            patch.setattr(app.recall, '_timed_sources', stop)
            assert await refresh() == 'failed'
            assert app.recall.failed == []
            await assert_suppressed()

        monkeypatch.setattr(app.recall, 'source', original)
        assert await refresh() == 'ready'
        result = (await app.dispatch('chats.search', {'query': 'peridot', 'scope': 'all'}))['result']
        assert [item['sessionId'] for item in result['items']] == [broken_id]
        assert result['coverage']['complete'] is True
    finally:
        await app.close()


@pytest.mark.parametrize(('mode', 'host', 'allowed'), [
    ('ask', 'prior', False), ('full', 'prior', False), ('ask', 'current', False), ('full', 'current', True),
])
async def test_work_bound_dormant_caller_keeps_work_gating_without_admission(
        tmp_path, monkeypatch, mode, host, allowed):
    ws = tmp_path / 'work-bound-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        dormant, _ = await _make_chat(app, title='Dormant', text='Dormant body.')
        keep, _ = await _make_chat(app, title='Keep', text='Active body.')
        # An unterminated generation delivering Work input. Admission retires one
        # left by a prior host; the saved view must apply the same fence.
        app._session(dormant).update(
            collaborationGeneration={'id': 'saved-generation', 'inputIds': ['work-input'], 'terminal': False},
            _collaborationHostInstanceId=app.instance_id if host == 'current' else 'prior-host')
        app.db.execute('INSERT INTO commands VALUES (?,?,?)',
                       ('work-input', 'fixture', '{"workAssociationRef": "work-reference"}'))
        app.db.commit()
        app._publish()
        _evict(app, keep)
        if mode == 'full':
            monkeypatch.setattr(app.access_mode, 'full', lambda *a, **kw: True)
        monkeypatch.setattr(app, '_admit_session', lambda *a, **kw: pytest.fail('Work guard admitted a dormant owner'))
        binding = {'_generationId': 'saved-generation', '_runtimeSessionId': dormant}

        checked = await app.app_bridge('work.effect.check', {
            'toolName': 'app_control', 'toolCallId': 'call', **binding,
            'toolInput': {'operation': 'dispatch', 'args': {'action': 'recall.refresh', 'args': {}}}}, dormant)
        assert checked['applicable'] is True and checked['allowed'] is allowed

        async def refresh():
            return await app.app_bridge('dispatch', {'action': 'recall.refresh', 'args': {}, **binding}, dormant)

        if allowed:
            assert (await refresh())['accepted'] is True
            await app.recall.task
        else:
            with pytest.raises(AppError) as refused:
                await refresh()
            assert refused.value.status == 409
            assert refused.value.code == 'work_execution_scope_invalid'
            assert app.recall.task is None
        assert [row['id'] for row in app.state['sessions']] == [keep]
    finally:
        await app.close()


async def test_failed_index_marker_survives_restart_until_a_clean_pass(tmp_path, monkeypatch):
    ws = tmp_path / 'restart-failed-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        broken_id, _ = await _make_chat(app, title='Notes', text='Old tourmaline reading.')
        keep_id, _ = await _make_chat(app, title='Keep', text='Unrelated.')
        await _refresh_without_session(app)
        app._message(app._session(broken_id), 'user', 'Superseding peridot reading.', 'text', inputOrigin='ui')
        app._publish()
        _evict(app, keep_id)
        original = app.recall.source

        def source(identity):
            if identity == broken_id:
                raise ValueError('unreadable')
            return original(identity)

        monkeypatch.setattr(app.recall, 'source', source)
        await app.dispatch('recall.refresh', {})
        await app.recall.task
        assert app.recall.state['status'] == 'partial'
    finally:
        await app.close()

    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        _finish_discovery(app)
        assert broken_id not in {row['id'] for row in app.state['sessions']}
        assert broken_id in app.recall.store.signatures()
        result = (await app.dispatch('chats.search', {'query': 'tourmaline', 'scope': 'all'}))['result']
        assert result['items'] == []
        assert result['coverage']['complete'] is False
        assert 'did not finish' in result['coverage']['notice']

        await _refresh_without_session(app)
        assert app.recall.unindexed == set()
        assert app.recall.store.db.execute('SELECT COUNT(*) FROM recall_unindexed').fetchone()[0] == 0
        result = (await app.dispatch('chats.search', {'query': 'peridot', 'scope': 'all'}))['result']
        assert [item['sessionId'] for item in result['items']] == [broken_id]
        assert result['coverage']['complete'] is True
    finally:
        await app.close()


async def test_failed_index_marker_is_cleared_when_its_source_is_removed(tmp_path):
    ws = tmp_path / 'removed-failed-ws'
    ws.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws, runtime=Runtime())
    try:
        indexed_id, _ = await _make_chat(app, title='Notes', text='Indexed.')
        await _refresh_without_session(app)
        # Pruning, and so removal, needs a completed discovery pass.
        app.state['sharedHistory']['reconciliation'] = {'phase': 'complete'}
        app.recall._mark_unindexed(indexed_id)
        app.recall._mark_unindexed('never-indexed-and-gone')

        def marked():
            return {row[0] for row in app.recall.store.db.execute('SELECT session_id FROM recall_unindexed')}

        app.recall.store.delete_sources([indexed_id])
        assert marked() == {'never-indexed-and-gone'}
        await _refresh_without_session(app)
        assert marked() == set() and app.recall.unindexed == set()
    finally:
        await app.close()


@pytest.mark.parametrize('change', ['moved', 'internal'])
async def test_recall_search_errors_follow_membership_after_fts(tmp_path, monkeypatch, change):
    import threading

    ws_a = tmp_path / 'fts-a'
    ws_b = tmp_path / 'fts-b'
    ws_a.mkdir()
    ws_b.mkdir()
    app = AppService(tmp_path / 'app', workspace=ws_a, runtime=Runtime())
    try:
        ws_a_id = app.state['workspaces'][0]['id']
        ws_b_id = await _add_workspace(app, ws_b, 'FtsBeta')
        caller, _ = await _make_chat(app, title='Caller', text='Caller.', workspace_id=ws_a_id)
        broken, _ = await _make_chat(app, title='Broken', text='Broken.', workspace_id=ws_a_id)

        original_source = app.recall.source

        def source(identity):
            if identity == broken:
                raise ValueError('unreadable')
            return original_source(identity)

        monkeypatch.setattr(app.recall, 'source', source)
        await app.dispatch('recall.refresh', {})
        await app.recall.task

        async def search():
            response = await app.app_bridge(
                'dispatch', {'action': 'recall.search', 'args': {'query': 'absent'}}, caller)
            return response['result']['coverage']

        assert [row['sessionId'] for row in (await search())['errors']] == [broken]

        loop = asyncio.get_running_loop()
        original_search = app.recall.store.search

        def search_while_changing(*args):
            result = original_search(*args)
            done = threading.Event()

            def apply():
                row = app._session(broken)
                if change == 'moved':
                    row.update(workspace=str(ws_b), workspaceId=ws_b_id)
                else:
                    row['sessionKind'] = 'internal'
                app._publish()
                done.set()

            loop.call_soon_threadsafe(apply)
            assert done.wait(timeout=5)
            return result

        monkeypatch.setattr(app.recall.store, 'search', search_while_changing)
        coverage = await search()
        assert coverage['errors'] == []
        assert coverage['errorCount'] == 0
    finally:
        await app.close()
