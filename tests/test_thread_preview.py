"""Thread reads stay passive and scoped to the requested conversation family."""
import copy
import json
import uuid
from unittest.mock import AsyncMock

import pytest

from amplifier_web.action_save_scope import COMMON, scope
from amplifier_web.errors import AppError
from amplifier_web.thread_preview import preview, threads
from test_automatic_history import app_factory, native_session, ObservedRuntime


def family(service):
    rows = {name: service._new_session({'title': name}, new_root=True)
            for name in ('Main', 'Worker', 'Grandchild', 'Commissioned', 'Other', 'Internal')}
    rows['Worker'].update(sessionKind='worker', parentId=rows['Main']['id'])
    rows['Grandchild'].update(sessionKind='worker', parentId=rows['Worker']['id'])
    rows['Commissioned']['collaboration'] = {
        'creatorSessionId': rows['Main']['id'], 'requestId': 'commissioned-test'}
    rows['Internal'].update(sessionKind='internal', parentId=rows['Main']['id'])
    service.state['sessions'] = list(rows.values())
    service.state['settings']['focusOnMyChats'] = True
    service.state['selectedSessionId'] = rows['Main']['id']
    service.clients.attach('thread-browser', kind='web')
    for row in rows.values():
        row['draft'] = 'Unsent private draft'
        row['manualUnread'] = 'keep-unread'
    return rows


@pytest.fixture
def thread_app(app_factory):
    service = app_factory()
    return service, family(service)


async def test_metadata_list_pages_expands_and_searches_without_body_reads(thread_app, monkeypatch):
    service, rows = thread_app
    monkeypatch.setattr(service, '_session', lambda *a, **k: pytest.fail('No source admission for a list'))
    monkeypatch.setattr(service.history.windows, 'read', AsyncMock(side_effect=AssertionError('No transcript read')))
    before = copy.deepcopy(service.state['sessions'])
    with service.clients.bind('thread-browser'):
        first = await threads(service, {'sessionId': rows['Main']['id'], 'limit': '1'})
        second = await threads(service, {'sessionId': rows['Main']['id'],
                                        'offset': str(first['nextOffset']), 'limit': '1',
                                        'directoryRevision': first['directoryRevision']})
        assert first['total'] == second['total'] == 2
        assert second['nextOffset'] is None
        assert {item['id'] for page in (first, second) for item in page['items']} == {
            rows['Worker']['id'], rows['Commissioned']['id']}
        assert all(item['thread']['role'] == 'subordinate' for item in first['items'])
        branch = await threads(service, {'sessionId': rows['Main']['id'],
                                         'parentId': rows['Worker']['id']})
        assert [item['id'] for item in branch['items']] == [rows['Grandchild']['id']]
        search = await threads(service, {'sessionId': rows['Main']['id'], 'query': 'Grandchild'})
        assert [item['id'] for item in search['items']] == [rows['Worker']['id']]
        assert search['parentId'] == rows['Main']['id']
        assert first['scope'] == {'sessionId': rows['Main']['id'], 'parentId': rows['Main']['id'],
                                  'query': '', 'status':'all', 'focusOnMyChats': True}
    assert service.state['sessions'] == before
    assert service.runtime.started == service.runtime.sent == service.runtime.stopped == []


@pytest.mark.parametrize('cold', [False, True])
async def test_saved_public_preview_paging_preserves_drafts_read_and_ownership(thread_app, monkeypatch, cold):
    service, rows = thread_app
    worker = rows['Worker']
    worker['messages'] = [
        {'id': str(i), 'role': 'user' if i % 2 == 0 else 'assistant', 'text': f'Public {i}',
         'attachments': [{'id': 'not-a-preview-attachment'}], 'execution': {'private': 'no'}}
        for i in range(45)]
    if cold:
        from amplifier_web.cold_display import ColdRecord
        from amplifier_web.resource_files import put
        reference = put(service.db, worker['messages'])
        worker = ColdRecord({**worker, '_coldFields': {'messages': reference}}, service.db)
        dict.pop(worker, 'messages')
        service.state['sessions'] = [worker if row['id'] == worker['id'] else row
                                     for row in service.state['sessions']]
    before = copy.deepcopy({key: value for key, value in dict.items(worker)})
    monkeypatch.setattr(service.history, 'ensure_loaded', AsyncMock(side_effect=AssertionError('No full load')))
    monkeypatch.setattr(service.cold_display, 'hydrate', lambda *a: pytest.fail('No cold hydration'))
    with service.clients.bind('thread-browser'):
        client_before = copy.deepcopy(service.clients.record())
        args = {'sessionId': worker['id'], 'parentId': rows['Main']['id']}
        first = await preview(service, args)
        assert set(first) == {'source', 'page','capturedAt'}
        assert set(first['source']) == {'id', 'title', 'thread', 'workspace', 'status'}
        assert first['source']['id'] == worker['id']
        assert [m['text'] for m in first['page']['items']] == [f'Public {i}' for i in range(25, 45)]
        second = await preview(service, {**args, 'before': first['page']['before']})
        assert [m['id'] for m in second['page']['items']] == [str(i) for i in range(5, 25)]
        third = await preview(service, {**args, 'before': second['page']['before']})
        assert [m['id'] for m in third['page']['items']] == [str(i) for i in range(5)]
        assert not third['page']['hasEarlier']
        assert all(m['displayOnly'] and set(m) <= {
            'id', 'role', 'text', 'createdAt', 'timestampKnown', 'displayOnly','textTruncated'}
            for m in first['page']['items'])
        assert service.clients.record() == client_before
        assert service.state['selectedSessionId'] == rows['Main']['id']
    assert {key: value for key, value in dict.items(worker)} == before
    assert service.runtime.started == service.runtime.sent == service.runtime.stopped == []


async def test_saved_preview_filters_private_internal_draft_and_nonmessage_rows(thread_app):
    service, rows = thread_app
    messages = [
        {'id': 'public', 'role': 'assistant', 'text': 'Public markdown\n\n' + 'long body ' * 600},
        {'id': 'system', 'role': 'system', 'text': 'SYSTEM SECRET'},
        {'id': 'tool', 'role': 'tool', 'text': 'TOOL SECRET'},
    ]
    for i, fields in enumerate([
        {'private': True}, {'draft': True}, {'hidden': True}, {'partial': True},
        {'visibility': 'internal'}, {'visibility': 'developer'}, {'visibility': 'private'},
        {'metadata': {'private': True}}, {'metadata': {'ephemeral': True}},
        {'metadata': {'amplifier_input': {'version': 1, 'kind': 'service'}}},
    ]):
        messages.append({'id': f'private-{i}', 'role': 'assistant', 'text': 'SECRET', **fields})
    rows['Worker']['messages'] = messages
    with service.clients.bind('thread-browser'):
        result = await preview(service, {'sessionId': rows['Worker']['id'], 'parentId': rows['Main']['id']})
    assert [m['id'] for m in result['page']['items']] == ['public']
    assert result['page']['items'][0]['text'] == messages[0]['text']
    assert 'SECRET' not in json.dumps(result)
    assert 'textDetail' not in result['page']['items'][0]


async def test_preview_large_public_text_is_bounded_without_deferred_handles(thread_app):
    service,rows=thread_app
    rows['Worker']['messages']=[{'id':'long','role':'assistant','text':'a'*100_000}]
    with service.clients.bind('thread-browser'):
        result=await preview(service,{'sessionId':rows['Worker']['id'],'parentId':rows['Main']['id']})
    item=result['page']['items'][0]
    assert len(item['text'])==16000 and item['textTruncated'] is True
    assert 'textDetail' not in item and result['page']['revision']


async def test_attention_status_and_query_revision_are_filtered_before_paging(thread_app):
    service,rows=thread_app
    rows['Grandchild']['approvals']=[{'id':'needs','status':'pending'}]
    with service.clients.bind('thread-browser'):
        args={'sessionId':rows['Main']['id'],'status':'attention'}
        result=await threads(service,args)
        assert [item['id'] for item in result['items']]==[rows['Worker']['id']]
        assert result['scope']['status']=='attention'
        with pytest.raises(AppError) as exc:
            await threads(service,{**args,'status':'all','offset':'1','directoryRevision':result['directoryRevision']})
        assert exc.value.status==409


@pytest.mark.parametrize('storage', ['view', 'cold', 'legacy'])
async def test_dormant_preview_does_not_admit_or_recover_the_source(thread_app, monkeypatch, storage):
    service, rows = thread_app
    worker = rows['Worker']
    count = 120 if storage == 'cold' else 25
    worker['messages'] = [{'id': f'saved-{i}', 'role': 'assistant', 'text': f'Dormant saved answer {i}'}
                          for i in range(count)]
    worker['status'] = 'working'
    service._publish_full(reason='Thread preview test fixture')
    if storage == 'legacy':
        value = json.loads(service.db.execute(
            "SELECT value FROM state_records WHERE kind='session' AND id=?", (worker['id'],)).fetchone()[0])
        value.pop('$viewPayload')
        service.db.execute("UPDATE state_records SET value=? WHERE kind='session' AND id=?",
                           (json.dumps(value), worker['id']))
    service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != worker['id']]
    service.projections.invalidate(state=service.state)
    assert service.directory.resolve(worker['id'])
    before = copy.deepcopy(service.state['sessions'])
    stored = list(service.db.execute('SELECT kind,id,value FROM state_records ORDER BY kind,id'))
    monkeypatch.setattr(service, '_admit_session',
                        lambda *a: pytest.fail('A passive preview must not admit or recover its dormant source'))
    monkeypatch.setattr(service, '_session', lambda *a, **k: pytest.fail('No mutable source access'))
    monkeypatch.setattr('amplifier_web.session_projection.hydrate',
                        lambda *a, **k: pytest.fail('No projection hydration'))
    with service.clients.bind('thread-browser'):
        args = {'sessionId': worker['id'], 'parentId': rows['Main']['id']}
        result = await preview(service, args)
        assert [item['text'] for item in result['page']['items']] == [
            f'Dormant saved answer {i}' for i in range(count - 20, count)]
        assert result['source']['status'] == 'working', 'Observation must not recover lifecycle'
        previous = await preview(service, {**args, 'before': result['page']['before']})
        assert [item['id'] for item in previous['page']['items']] == [
            f'saved-{i}' for i in range(max(0, count - 40), count - 20)]
    assert service.state['sessions'] == before
    assert list(service.db.execute('SELECT kind,id,value FROM state_records ORDER BY kind,id')) == stored


@pytest.mark.parametrize('cold', [False, True])
async def test_dormant_same_id_body_change_invalidates_saved_cursor(thread_app, cold):
    service, rows = thread_app
    worker = rows['Worker']
    worker['messages'] = [{'id': str(i), 'role': 'assistant', 'text': str(i)}
                          for i in range(120 if cold else 25)]

    def save_and_evict():
        service._publish_full(reason='Changed dormant message test fixture')
        service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != worker['id']]
        service.projections.invalidate(state=service.state)

    save_and_evict()
    args = {'sessionId': worker['id'], 'parentId': rows['Main']['id']}
    with service.clients.bind('thread-browser'):
        first = await preview(service, args)
        worker['messages'][0]['text'] = 'Changed without replacing message identity'
        service.state['sessions'].append(worker)
        save_and_evict()
        with pytest.raises(ValueError):
            await preview(service, {**args, 'before': first['page']['before']})


async def test_passive_reader_discards_view_when_durable_source_changes_during_read(thread_app, monkeypatch):
    service, rows = thread_app
    worker = rows['Worker']
    worker['messages'] = [{'id': 'saved', 'role': 'assistant', 'text': 'Original'}]
    service._publish_full(reason='Async durable source test fixture')
    service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != worker['id']]
    service.projections.invalidate(state=service.state)
    read = service.history.windows._read_job

    async def changed(work):
        result = await read(work)
        # Replace only the exact authoritative view pointer during the await.
        from amplifier_web.resource_files import put
        pointer = json.loads(service.db.execute(
            "SELECT value FROM state_records WHERE kind='session' AND id=?", (worker['id'],)).fetchone()[0])
        pointer['$viewPayload'] = put(service.db, {
            'id': worker['id'], 'messages': [{'id': 'saved', 'role': 'assistant', 'text': 'Replaced'}]})
        service.db.execute("UPDATE state_records SET value=? WHERE kind='session' AND id=?",
                           (json.dumps(pointer), worker['id']))
        return result

    monkeypatch.setattr(service.history.windows, '_read_job', changed)
    with service.clients.bind('thread-browser'):
        with pytest.raises(ValueError, match='source changed'):
            await preview(service, {'sessionId': worker['id'], 'parentId': rows['Main']['id']})


@pytest.mark.parametrize('dormant', [False, True])
async def test_native_preview_uses_public_blocks_without_hydration(thread_app, monkeypatch, dormant):
    from pathlib import Path
    from amplifier_web.session_files import project_slug
    service, rows = thread_app
    worker = rows['Worker']
    native_session(Path(worker['workspace']), worker['id'], [
        {'role': 'user', 'content': 'Saved public question'},
        {'role': 'assistant', 'content': [
            {'type': 'thinking', 'thinking': 'THINKING SECRET'},
            {'type': 'text', 'text': 'INTERNAL SECRET', 'visibility': 'internal'},
            {'type': 'text', 'text': 'Saved public answer'}]},
        {'role': 'assistant', 'content': 'PRIVATE SECRET', 'metadata': {'private': True}},
        {'role': 'assistant', 'content': 'HIDDEN SECRET', 'hidden': True},
        {'role': 'user', 'content': 'RECOVERY SECRET', 'metadata': {'amplifier_recovery_reference': True}},
        {'role': 'tool', 'content': 'TOOL SECRET'},
    ], metadata={'parent_id': rows['Main']['id']})
    worker.update(nativeProject=project_slug(worker['workspace']),
                  nativeIdentity=worker['id'], historyManaged=True)
    rows['Main']['nativeProject'] = worker['nativeProject']
    if dormant:
        service._publish_full(reason='Dormant native preview test fixture')
        service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != worker['id']]
        service.projections.invalidate(state=service.state)
    monkeypatch.setattr(service, '_session', lambda *a, **k: pytest.fail('No mutable source access'))
    monkeypatch.setattr(service.cold_display, 'hydrate', lambda *a: pytest.fail('No canonical hydration'))
    with service.clients.bind('thread-browser'):
        result = await preview(service, {'sessionId': worker['id'], 'parentId': rows['Main']['id']})
    assert [m['text'] for m in result['page']['items']] == ['Saved public question', 'Saved public answer']
    assert result['page']['coverage']['kind'] == 'native-saved'
    assert 'SECRET' not in json.dumps(result)
    assert worker['messages'] == []


@pytest.mark.parametrize('change', [
    'disabled', 'relationship', 'source', 'main', 'internal', 'deleted', 'hidden',
])
async def test_preview_rechecks_source_relationship_and_feature_after_await(thread_app, monkeypatch, change):
    from amplifier_web.session_identity import native_id, project
    service, rows = thread_app
    worker, main = rows['Worker'], rows['Main']
    worker['messages'] = [{'id': 'saved', 'role': 'assistant', 'text': 'Never return a stale source'}]
    read = service.history.windows.read

    async def changed(*args, **kwargs):
        result = await read(*args, **kwargs)
        if change == 'disabled':
            service.state['settings']['focusOnMyChats'] = False
        elif change == 'relationship':
            worker['parentId'] = rows['Other']['id']
        elif change == 'source':
            worker['createdAt'] += 1
        elif change == 'main':
            main['createdAt'] += 1
        elif change == 'internal':
            worker['sessionKind'] = 'internal'
        elif change == 'deleted':
            worker['_deleting'] = True
        elif change == 'hidden':
            service.state['hiddenNativeSessions'] = [
                uuid.uuid5(uuid.NAMESPACE_URL, f'amplifier-native:{project(worker)}/{native_id(worker)}').hex]
        return result

    monkeypatch.setattr(service.history.windows, 'read', changed)
    with service.clients.bind('thread-browser'):
        with pytest.raises(AppError):
            await preview(service, {'sessionId': worker['id'], 'parentId': main['id']})


async def test_nonselected_badge_and_selection_change_do_not_select_or_retarget(thread_app, monkeypatch):
    service, rows = thread_app
    service.clients.records['thread-browser']['selectedSessionId'] = rows['Other']['id']
    worker = rows['Worker']
    worker['messages'] = [{'id': 'saved', 'role': 'assistant', 'text': 'Requested source'}]
    read = service.history.windows.read

    async def changed(*args, **kwargs):
        result = await read(*args, **kwargs)
        # A different user navigation can complete while this read runs. Its
        # selection is not the preview's authority and must not be undone.
        service.clients.record()['selectedSessionId'] = rows['Commissioned']['id']
        return result

    with service.clients.bind('thread-browser'):
        result = await threads(service, {'sessionId': rows['Main']['id']})
        assert result['total'] == 2
        assert service.state['selectedSessionId'] == rows['Other']['id']
        monkeypatch.setattr(service.history.windows, 'read', changed)
        result = await preview(service, {'sessionId': worker['id'], 'parentId': rows['Main']['id']})
        assert result['source']['id'] == worker['id']
        assert result['source']['thread']['readOnlyReason']
        assert service.state['selectedSessionId'] == rows['Commissioned']['id']


@pytest.mark.parametrize('change', ['missing', 'query', 'parent', 'rename', 'relationship', 'display'])
async def test_pagination_requires_unchanged_directory_revision_and_scope(thread_app, change):
    service, rows = thread_app
    with service.clients.bind('thread-browser'):
        args = {'sessionId': rows['Main']['id'], 'limit': '1'}
        first = await threads(service, args)
        args.update(offset='1', directoryRevision=first['directoryRevision'])
        if change == 'missing':
            args.pop('directoryRevision')
        elif change == 'query':
            args['query'] = 'Worker'
        elif change == 'parent':
            args['parentId'] = rows['Worker']['id']
        elif change == 'rename':
            rows['Worker']['title'] = 'Renamed worker'
        elif change == 'relationship':
            rows['Worker']['parentId'] = rows['Other']['id']
        elif change == 'display':
            service.state['conversationOrganization']['threadDisplay'] = {
                rows['Commissioned']['id']: {'mode': 'primary', 'revision': 1}}
        with pytest.raises(AppError) as error:
            await threads(service, args)
        assert error.value.status == 409


@pytest.mark.parametrize('target', ['Other', 'Internal', 'Main'])
async def test_unrelated_internal_and_main_sources_are_refused_before_read(thread_app, monkeypatch, target):
    service, rows = thread_app
    monkeypatch.setattr(service.history.windows, 'read', AsyncMock(side_effect=AssertionError('No unauthorized read')))
    with service.clients.bind('thread-browser'):
        with pytest.raises(AppError):
            await preview(service, {'sessionId': rows[target]['id'], 'parentId': rows['Main']['id']})


async def test_missing_browser_and_disabled_feature_refuse_both_reads(thread_app, monkeypatch):
    service, rows = thread_app
    monkeypatch.setattr(service.history.windows, 'read', AsyncMock(side_effect=AssertionError('No read')))
    for client in (None, 'thread-browser'):
        service.state['settings']['focusOnMyChats'] = client is None
        with service.clients.bind(client):
            with pytest.raises(AppError):
                await threads(service, {'sessionId': rows['Main']['id']})
            with pytest.raises(AppError):
                await preview(service, {'sessionId': rows['Worker']['id'], 'parentId': rows['Main']['id']})


async def test_invalid_and_cross_source_cursors_are_refused(thread_app):
    service, rows = thread_app
    for key in ('Worker', 'Commissioned'):
        rows[key]['messages'] = [{'id': f'{key}-{i}', 'role': 'assistant', 'text': str(i)} for i in range(25)]
    with service.clients.bind('thread-browser'):
        first = await preview(service, {'sessionId': rows['Worker']['id'], 'parentId': rows['Main']['id']})
        for cursor in ('not-a-cursor', first['page']['before']):
            with pytest.raises((ValueError, AppError)):
                await preview(service, {'sessionId': rows['Commissioned']['id'],
                                        'parentId': rows['Main']['id'], 'before': cursor})


async def test_display_action_is_discovered_revisioned_and_global_only(thread_app):
    from amplifier_web.service import ACTION_DEFINITIONS
    service, rows = thread_app
    action = 'session.threadDisplay'
    assert action in ACTION_DEFINITIONS
    args = {'id': rows['Worker']['id'], 'mode': 'primary', 'expectedRevision': 0}
    assert scope(service, action, args) == (set(), COMMON | {'conversationOrganization'})
    before = copy.deepcopy(service.state['sessions'])
    with service.clients.bind('thread-browser'):
        result = await service.dispatch(action, args, include_state=False)
        assert result['accepted']
        assert service.state['conversationOrganization']['threadDisplay'][args['id']] == {
            'mode': 'primary', 'revision': 1}
        with pytest.raises(AppError):
            await service.dispatch(action, args, include_state=False)
        assert (await service.dispatch(action, {**args, 'mode': 'auto', 'expectedRevision': 1},
                                       include_state=False))['accepted']
        assert service.state['selectedSessionId'] == rows['Main']['id']
    # Organization does not rewrite native ancestry, messages, drafts or unread.
    for old, current in zip(before, service.state['sessions']):
        for key in ('id', 'parentId', 'nativeParentId', 'sessionKind', 'messages', 'draft', 'manualUnread'):
            assert old.get(key) == current.get(key)


async def test_http_routes_require_auth_and_bound_browser_and_are_no_store(tmp_path, aiohttp_client):
    from amplifier_web.server import create_app
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    app = await create_app(tmp_path / 'app', workspace=workspace, runtime=ObservedRuntime(),
                           voice=False, background_updates=False, preload_providers=False,
                           background_work=False)
    service = app['service']
    rows = family(service)
    rows['Worker']['messages'] = [{'id': 'saved', 'role': 'assistant', 'text': 'Saved public answer'}]
    client = await aiohttp_client(app)
    urls = [
        '/api/threads?sessionId=' + rows['Main']['id'],
        '/api/thread-preview?sessionId=' + rows['Worker']['id'] + '&parentId=' + rows['Main']['id'],
    ]
    for url in urls:
        response = await client.get(url)
        assert response.status == 401
        response = await client.get(url, headers={'Authorization': 'Bearer ' + app['control_token']})
        assert response.status == 403
        response = await client.get(url, headers={
            'Authorization': 'Bearer ' + app['control_token'], 'X-Amplifier-Client': 'thread-browser'})
        assert response.status == 200, await response.text()
        assert response.headers['Cache-Control'] == 'no-store'
        assert await response.json()