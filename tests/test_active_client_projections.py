"""Large-library work is shared; client observations and drafts stay private."""
import pytest

from amplifier_web import chat_navigation, workspace_navigation
from amplifier_web.service import AppError
from test_automatic_history import app_factory
from test_browser_state import catalog
from test_shell_modules import settled_resources


def fixture(app_factory, count=1000):
    app = app_factory()
    rows = catalog(app, count=count, workers=2, workspaces=4)
    # These projection tests deliberately exercise a large admitted working set
    # and retain mutable owner aliases. Ordinary bounded admission is covered
    # separately by the 27k directory/residency acceptance tests.
    app.state['sessions'] = list(rows)  # Separate list keeps each borrowed owner alias explicit.
    for queue in list(app.queues):
        app.unsubscribe(queue)
    for index in range(4):
        record = app.clients.attach(f'client-{index}')
        record.update(selectedSessionId=rows[index]['id'], selectedWorkspaceId=rows[index]['workspaceId'])
        record['drafts'][rows[index]['id']] = f'Private {index}'
    return app, rows


async def test_publication_shares_indexes_without_copying_full_catalog(app_factory, monkeypatch):
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: 1_800_000_000)
    app, rows = fixture(app_factory)
    app._projections = None  # Measure a cold publication independently of fixture setup.
    builds, projected, queues = [], [], []
    original_index, original_chats, original_project = workspace_navigation._index, app.directory.chats, app.clients.project
    monkeypatch.setattr(workspace_navigation, '_index', lambda state, **kwargs: (builds.append('workspace'), original_index(state, **kwargs))[1])
    monkeypatch.setattr(chat_navigation, 'registry', lambda state: pytest.fail('Directory publication built the full in-memory catalog'))
    monkeypatch.setattr(app.directory, 'chats', lambda state, **kwargs: (builds.append('chat'), original_chats(state, **kwargs))[1])
    monkeypatch.setattr(app.clients, 'project', lambda state: (projected.append(len(state['sessions'])), original_project(state))[1])
    monkeypatch.setattr(app, 'state_context', lambda: pytest.fail('Browser publication projected the full catalog'))
    for index in range(4):
        with app.clients.bind(f'client-{index}'):
            queues.append(app.subscribe())
    app._publish()
    assert builds.count('workspace') == 0 and builds.count('chat') == 0
    assert len(projected) == 4 and max(projected) < 250
    for index, queue in enumerate(queues):
        state = queue.get_nowait()
        assert state['selectedSessionId'] == rows[index]['id']
        assert next(row for row in state['sessions'] if row['id'] == rows[index]['id'])['draft'] == f'Private {index}'
        with app.clients.bind(f'client-{index}'):
            app.shell.inspect(f'client-{index}', snapshots=True)
    # Shell modules may request their own bounded pages; they must not rebuild
    # a full in-memory registry (forbidden above) or the shared workspace index.
    assert builds.count('workspace') == 1
    after_shells = builds.count('chat')
    rows[-3]['error'] = 'New off-page error'
    app._save()  # Saving without a revision change must still invalidate indexes.
    with app.clients.bind('client-0'):
        assert rows[-3]['id'] in app.browser_state()['attention']['sessions']
    assert builds.count('workspace') == 1 and builds.count('chat') == after_shells


async def test_streaming_only_commits_changed_record_and_skips_unrelated_client(app_factory, monkeypatch):
    from amplifier_web.session_projection import view_path
    app, rows = fixture(app_factory, count=200)
    for row in rows[:2]:
        row['historyManaged'] = False
    queues = []
    for number in range(2):
        with app.clients.bind(f'client-{number}'):
            queues.append(app.subscribe())
            app.browser_state()
    unrelated = view_path(app.data_dir, rows[1])
    app._save()
    before = unrelated.read_bytes(), unrelated.stat().st_mtime_ns
    builds = []
    original = app.directory.chats
    monkeypatch.setattr(app.directory, 'chats',
                        lambda state, **kwargs: (builds.append('chat'), original(state, **kwargs))[1])
    # Prime once after the unscoped fixture save.
    with app.clients.bind('client-0'):
        app.browser_state()
    builds.clear()
    await app.on_runtime_event('assistant.delta', {'sessionId': rows[0]['id'], 'text': 'Scoped'})
    await app._flush_pending_progress()
    assert queues[1].empty()
    first = queues[0].get_nowait()
    assert next(row for row in first['sessions'] if row['id'] == rows[0]['id'])['streaming'] == 'Scoped'
    assert (unrelated.read_bytes(), unrelated.stat().st_mtime_ns) == before
    assert builds == []
    # Reconnect is a fresh bounded snapshot, not a replay of execution.
    with app.clients.bind('client-1'):
        latest = app.browser_state()
    assert latest['revision'] == app.state['revision']
    assert latest['view']['draft'] == 'Private 1'


async def test_mixed_dirty_scope_preserves_union_and_failed_commit_for_retry(app_factory, monkeypatch):
    app, rows = fixture(app_factory, count=20)
    for row in rows[:3]:
        row['historyManaged'] = False
    app._save()
    rows[2]['draft'] = 'C introduced by the failed publication'
    await app.on_runtime_event('assistant.delta', {'sessionId': rows[0]['id'], 'text': 'A'})
    await app.on_runtime_event('assistant.delta', {'sessionId': rows[1]['id'], 'text': 'B'})
    save = app._save
    def fail():
        raise OSError('Scoped save refused')
    monkeypatch.setattr(app, '_save', fail)
    revision = app.state['revision']
    with pytest.raises(OSError):
        app._publish(session_ids={rows[2]['id']})
    assert app.state['revision'] == revision
    scopes = []
    def observed():
        scopes.append(app._publish_save_scope)
        save()
    monkeypatch.setattr(app, '_save', observed)
    # A plain retry flush must retain C without the caller resupplying it.
    await app._flush_pending_progress()
    assert scopes == [{row['id'] for row in rows[:3]}]
    assert not app._progress_dirty
    import json
    from amplifier_web.session_projection import view_path
    assert json.loads(view_path(app.data_dir, rows[2]).read_text())['draft'] == rows[2]['draft']


async def test_slow_scoped_subscriber_gets_latest_affected_revision_not_unrelated_detail(app_factory):
    app, rows = fixture(app_factory, count=20)
    with app.clients.bind('client-0'):
        queue = app.subscribe(session_id=rows[0]['id'])
    for number in range(6):
        await app.on_runtime_event('assistant.delta', {'sessionId': rows[0]['id'], 'text': str(number)})
        await app._flush_pending_progress()
    # Latest-only SubscriberSlot coalesces rapid state frames to the newest revision
    # instead of holding 4 stale snapshot copies in a FIFO queue.
    assert queue.qsize() == 1
    latest = queue.get_nowait()
    assert latest['revision'] == app.state['revision']
    assert latest['sessions'][0]['streaming'] == '012345'
    # Unrelated detail commits do not needlessly copy or queue X's body.
    app._publish(session_ids={rows[1]['id']}, detail_only=True)
    assert queue.empty()
    with app.clients.bind('client-0'):
        assert app.session_state(rows[0]['id'])['revision'] == app.state['revision']


async def test_worker_summary_detail_targets_parent_view_not_other_client(app_factory):
    app, rows = fixture(app_factory, count=20)
    child = next(row for row in rows if row.get('parentId') == rows[0]['id'])
    app.clients.records['client-0']['view'].update(panel='subagent-history',
        subagentHistory={'sessionId': rows[0]['id'], 'filter': '', 'index': 0})
    queues = []
    for number in range(2):
        with app.clients.bind(f'client-{number}'):
            queues.append(app.subscribe())
            app.browser_state()
    child['title'] = 'Changed worker summary'
    app._publish(session_ids={child['id']}, detail_only=True)
    assert queues[1].empty()
    frame = queues[0].get_nowait()
    assert any(row['title'] == 'Changed worker summary' for row in frame['subagentNavigation']['items'])


async def test_scoped_rename_updates_shared_navigation_without_rebuilding_other_body(app_factory, monkeypatch):
    from amplifier_web import browser_state
    app, rows = fixture(app_factory, count=20)
    # This case mutates canonical saved messages. Native-managed rows instead
    # project their native file windows, independently of these saved bodies.
    for row in rows[:2]:
        row['historyManaged'] = False
    queues = []
    for number in range(2):
        with app.clients.bind(f'client-{number}'):
            queues.append(app.subscribe())
            app.browser_state()
    reads = []
    original = app.history.windows.read
    async def read(identity, **kwargs):
        reads.append(identity)
        return await original(identity, **kwargs)
    monkeypatch.setattr(app.history.windows, 'read', read)
    def full_body(*args, **kwargs):
        raise AssertionError('Bound browser must not rebuild a full canonical body')
    monkeypatch.setattr(browser_state, 'project', full_body)
    rows[0]['title'] = 'Updated title'
    app._publish(session_ids={rows[0]['id']})
    assert rows[1]['id'] not in reads
    b = queues[1].get_nowait()
    assert 'chatNavigation' not in b
    with app.clients.bind('client-1'):
        navigation = app.projections.chats({**app.state, 'attention': app.projections.attention(app.state)})
    assert any(row['title'] == 'Updated title' for row in navigation['items'])
    assert b['view']['draft'] == 'Private 1'
    # Unscoped same-revision saves remain conservative, including in-place edits.
    rows[1]['messages'] = [{'id': 'new', 'role': 'assistant', 'text': 'Fresh body'}]
    app._save()
    with app.clients.bind('client-1'):
        # A save may retire the newly committed body. Await its actual bounded
        # display reader; an old cached page must never satisfy this observation.
        await app.history.refresh_session(rows[1]['id'])
        latest = app.browser_state()
    assert len(reads) <= 1 and all(identity == rows[1]['id'] for identity in reads)
    assert next(row for row in latest['sessions'] if row['id'] == rows[1]['id'])['messages'][0]['text'] == 'Fresh body'


async def test_clients_share_navigation_despite_layout_and_private_draft_differences(app_factory, monkeypatch):
    from amplifier_web import browser_state
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: 1_800_000_000)
    app, rows = fixture(app_factory)
    app._projections = None  # Measure a cold publication independently of fixture setup.
    builds, queues = [], []
    for module, name, label in ((workspace_navigation, 'snapshot', 'workspace'),
                                (app.directory, 'chats', 'chat'),
                                (browser_state, 'navigation', 'browser')):
        original = getattr(module, name)
        def observed(*args, _original=original, _label=label, **kwargs):
            builds.append(_label)
            return _original(*args, **kwargs)
        monkeypatch.setattr(module, name, observed)
    for index in range(4):
        selected = rows[index // 2]
        record = app.clients.records[f'client-{index}']
        record.update(selectedSessionId=selected['id'], selectedWorkspaceId=selected['workspaceId'])
        record['drafts'][selected['id']] = f'Only client {index}'
        record['view'].update(navExpanded=index % 2 == 0, navPinned=index % 2 == 1,
                              navWidth=250 + index * 40, panel='settings' if index % 2 else None)
        with app.clients.bind(f'client-{index}'):
            queues.append(app.subscribe())
    app._publish()
    assert builds == []  # Ordinary browser frames construct no navigation pages.
    for index, queue in enumerate(queues):
        state = queue.get_nowait()
        selected = rows[index // 2]
        assert state['selectedSessionId'] == selected['id']
        assert state['view']['navWidth'] == 250 + index * 40
        assert state['view']['draft'] == f'Only client {index}'
        assert next(row for row in state['sessions'] if row['id'] == selected['id'])['draft'] == f'Only client {index}'
        with app.clients.bind(f'client-{index}'):
            live = app.state_context()
            for key in ('chatNavigation', 'headerChatNavigation', 'subagentNavigation', 'workspaceExplorer'):
                assert key not in state and key in live
    # Explicit custom-component contexts still share identical navigation views.
    assert builds.count('workspace') == builds.count('browser') == 2
    assert builds.count('chat') == 4


async def test_projection_queries_share_only_unaffected_navigation(app_factory):
    from amplifier_web.state_projections import StateProjections
    app, rows = fixture(app_factory)
    projections = StateProjections()
    state = dict(app.state)
    first = projections.browser(state)
    # Selecting another chat in the same workspace cannot change the explorer.
    selected = {**state, 'selectedSessionId': rows[4]['id']}
    selection = projections.browser(selected)
    assert selection['workspaceExplorer'] is first['workspaceExplorer']
    assert selection['chatNavigation']['scope']['selectedSessionId'] == rows[4]['id']
    assert selection['subagentNavigation']['scope']['sessionId'] == rows[4]['id']
    # Each query family retains its own controls, without evicting the others.
    workspace = {**state, 'view': {**state['view'], 'navWorkspaceMode': 'recent'}}
    explorer = projections.browser(workspace)
    assert explorer['chatNavigation'] is first['chatNavigation']
    assert explorer['subagentNavigation'] is first['subagentNavigation']
    assert explorer['workspaceExplorer']['mode'] == 'recent'
    chats = {**state, 'view': {**state['view'], 'navFilter': 'Conversation 999'}}
    filtered = projections.browser(chats)
    assert filtered['workspaceExplorer'] is first['workspaceExplorer']
    assert [row['id'] for row in filtered['chatNavigation']['items']] == [rows[999]['id']]
    workers = {**state, 'view': {**state['view'], 'subagentHistory': {'sessionId': rows[4]['id']}}}
    history = projections.browser(workers)
    assert history['chatNavigation'] is first['chatNavigation']
    assert history['workspaceExplorer'] is first['workspaceExplorer']
    assert history['subagentNavigation']['scope']['sessionId'] == rows[4]['id']


async def test_cached_client_filter_page_and_selection_scopes_match_uncached_reads(app_factory):
    from amplifier_web import browser_state
    from amplifier_web.state_projections import StateProjections
    app, rows = fixture(app_factory)
    rows[8]['completion'] = {'id': 'ready', 'at': 10}
    app.state['conversationOrganization'] = {'archived': {rows[12]['id']: {}},
        'collections': [{'id': 'selected', 'name': 'Selected', 'sessionIds': [rows[4]['id'], rows[8]['id']]}]}
    projections = StateProjections()
    for index in range(4):
        with app.clients.bind(f'client-{index}'):
            selected = app.state['selectedSessionId']
            workspace = app.state['selectedWorkspaceId']
            patches = [{}, {'navExpanded': False, 'navWidth': 360, 'draft': 'Private'},
                {'navChatScope': 'workspace'}, {'navFilter': 'Conversation 99'},
                {'navStatusFilter': 'unread'}, {'navStatusFilter': 'working'},
                {'navArchive': 'archived'}, {'navCollection': 'selected'},
                {'navChatPage': {'mode': 'all', 'workspaceId': None, 'filter': '', 'selectedSessionId': selected, 'index': 2}},
                {'navWorkspaceMode': 'recent'},
                {'navWorkspaceBrowseFor': workspace, 'navWorkspaceFilter': 'project-1', 'navWorkspacePage': 2},
                {'navWorkspaceBrowseFor': workspace, 'navWorkspacePath': rows[index]['workspace']},
                {'subagentHistory': {'sessionId': rows[0]['id'], 'filter': '1001', 'index': 1}}]
            for patch in patches:
                state = {**app.state, 'view': {**app.state['view'], **patch}}
                scoped = {**state, 'attention': projections.attention(state)}
                expected = {**browser_state.navigation(scoped), 'attention': scoped['attention'],
                            'workspaceExplorer': workspace_navigation.snapshot(scoped)}
                assert projections.browser(state) == expected


async def test_device_observations_keep_agent_visibility_without_saves_or_cache_churn(app_factory, monkeypatch):
    app, _ = fixture(app_factory, count=20)
    with app.clients.bind('client-0'):
        before = app.browser_state()
        revision = app.state['revision']
        with monkeypatch.context() as patch:
            patch.setattr(app, '_save', lambda: pytest.fail('An observation saved the app'))
            for text in ('First screen', 'Current screen'):
                await app.update_device({'clientId': 'client-0', 'visibleText': text, 'controls': [{'label': text}]})
            assert app.get_state()['devices']['client-0']['visibleText'] == 'Current screen'
            assert app.browser_state() is before and app.state['revision'] == revision
            with pytest.raises(AppError, match='another client'):
                await app.update_device({'clientId': 'client-1'})


async def test_session_streams_share_duplicate_projection_and_keep_private_drafts(app_factory, monkeypatch):
    app, rows = fixture(app_factory, count=20)
    sid = rows[0]['id']
    rows[0]['messages'] = [{'id': str(i), 'role': 'assistant', 'text': str(i)} for i in range(520)]
    queues = []
    for identity in ('client-0', 'client-0', 'client-1'):
        with app.clients.bind(identity):
            queues.append(app.subscribe(session_id=sid))
    app.clients.records['client-1']['drafts'][sid] = 'Other private draft'
    monkeypatch.setattr(app, 'browser_state', lambda *a, **kw: pytest.fail('Session stream built browser navigation'))
    app._publish()
    first, duplicate, other = [queue.get_nowait() for queue in queues]
    assert first is duplicate and first is not other
    assert len(first['sessions']) == 1 and len(first['sessions'][0]['messages']) == 520
    assert first['sessions'][0]['subagentCount'] == 2
    assert first['sessions'][0]['draft'] == 'Private 0'
    assert other['sessions'][0]['draft'] == 'Other private draft'
    app.state['sessions'] = [row for row in app.state['sessions'] if row['id'] != sid]
    app.forget_session_records({sid})
    app._publish()
    assert all(queue.get_nowait()['sessions'] == [] for queue in queues)


async def test_workspace_preferences_do_not_evict_other_clients_or_stale_on_file_change(app_factory, monkeypatch):
    app, rows = fixture(app_factory, count=20)
    from pathlib import Path
    paths = []
    for index in range(2):
        path = Path(rows[index]['workspace']) / '.amplifier/settings.yaml'
        path.parent.mkdir(parents=True)
        path.write_text(f'voice:\n  preferred_model: voice-{index}\n')
        paths.append(path)
    from amplifier_web import shared_settings
    original, reads = shared_settings.read_settings, []
    def settings(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(shared_settings, 'read_settings', settings)
    def read(identity):
        with app.clients.bind(identity):
            return app.browser_state()
    first, second = read('client-0'), read('client-1')
    assert first['settings']['preferredVoice'] == 'voice-0'
    assert second['settings']['preferredVoice'] == 'voice-1'
    assert read('client-0') is first and read('client-1') is second
    assert len(reads) == 2
    paths[0].write_text('voice:\n  preferred_model: updated-voice\n')
    assert read('client-0')['settings']['preferredVoice'] == 'updated-voice'
    assert read('client-1') is second
    assert len(reads) == 3


def register_shell_resources(app):
    from amplifier_web.shell_resources import scope_for
    app.shell.resources.register('client-0', 1, ['chatNavigation'], scope_for(app.state))


def chat_resource(frame):
    return frame['shellResources']['instances']['chats']['resources']['chatNavigation']


async def test_shell_resources_track_offpage_navigation_not_unrelated_progress(app_factory):
    app, rows = fixture(app_factory)
    with app.clients.bind('client-0'):
        register_shell_resources(app)
        await settled_resources(app, 'client-0')
        original = app.browser_state()
        visible = {row['id'] for row in chat_resource(original)['value']['chatNavigation']['items']}
        target = next(row for row in reversed(rows[:1000])
                      if row['workspaceId'] == rows[0]['workspaceId'] and row['id'] not in visible)
        rows[0]['streaming'] = 'A delta with unchanged navigation facts'
        app.state['diagnostics']['local']['sampleCount'] = 42
        app._publish()
        assert app.browser_state()['shellResources'] == original['shellResources']
        target['title'] = 'Renamed off page'
        app._publish()
        # Descriptor identity stays stable; a newly requested filtered page
        # must still observe a change outside the previous bounded page.
        await app.dispatch('shell.view.update', {'clientId':'client-0', 'instanceId':'chats',
                           'patch':{'navFilter':'Renamed off page'}})
        await settled_resources(app, 'client-0')
        changed = app.browser_state()
        assert changed['shellBootstrapKey'] == original['shellBootstrapKey']
        assert [row['id'] for row in chat_resource(changed)['value']['chatNavigation']['items']] == [target['id']]
        target['approvals'] = [{'id': 'permission', 'status': 'pending'}]
        app._save()
        await settled_resources(app, 'client-0')
        latest = app.browser_state()
        assert chat_resource(latest)['revision'] > chat_resource(changed)['revision']
        assert chat_resource(latest)['value'] != chat_resource(changed)['value']


async def test_cached_browser_and_uncached_agent_navigation_share_attention_filters(app_factory):
    app, rows = fixture(app_factory)
    rows[900]['completion'] = {'id': 'ready', 'at': 10}
    with app.clients.bind('client-0'):
        app.state['view']['navStatusFilter'] = 'unread'
        app._save()
        assert 'chatNavigation' not in app.browser_state()
        browser = app.projections.chats({**app.state, 'attention': app.projections.attention(app.state)})
        agent = app.get_state()['chatNavigation']
        assert [row['id'] for row in browser['items']] == [rows[900]['id']]
        assert browser == agent


async def test_ordinary_snapshots_repair_a_dropped_shell_invalidation(app_factory):
    app, _ = fixture(app_factory, count=20)
    with app.clients.bind('client-0'):
        register_shell_resources(app)
        await settled_resources(app, 'client-0')
        queue = app.subscribe()
        first = app.browser_state()
        await app.dispatch('shell.view.update', {'clientId': 'client-0', 'instanceId': 'chats', 'patch': {'navFilter': 'changed'}})
        immediate = app.browser_state()
        context = immediate['shellResources']['instances']['chats']['resources']['context']
        assert context['value']['view']['navFilter'] == 'changed'
        assert context['value']['viewRevision'] > first['shellResources']['instances']['chats']['resources']['context']['value']['viewRevision']
        assert immediate['shellBootstrapKey'] == first['shellBootstrapKey']
        # Controller metadata is immediate; the page is an independently bounded
        # read. Settle that actual owner before testing loss of its queued update.
        await settled_resources(app, 'client-0')
        completed = app.browser_state()
        assert chat_resource(completed)['value']['chatNavigation']['total'] == 0
        for _ in range(4):
            app._publish()
        frames = []
        while not queue.empty():
            frames.append(queue.get_nowait())
        assert frames
        assert all('shellClientId' not in frame for frame in frames)
        assert all(frame['shellResources'] == completed['shellResources'] for frame in frames)
        assert all(frame['shellResources']['demandId'] == 1 for frame in frames)
        app.unsubscribe(queue)


def test_shared_workspace_index_preserves_duplicate_registration_selection():
    from amplifier_web.state_projections import StateProjections
    state = {'sessions': [{'id': 'a', 'workspaceId': 'one'}, {'id': 'b', 'workspaceId': 'two'}],
             'workspaces': [{'id': identity, 'path': '/work/shared', 'name': identity, 'available': True} for identity in ('one', 'two')],
             'selectedWorkspaceId': 'one', 'view': {}}
    projections = StateProjections()
    first = projections.workspaces(state)
    state['selectedWorkspaceId'] = 'two'
    second = projections.workspaces(state)
    assert first['selected']['workspaceId'] == first['rows'][0]['workspaceId'] == 'one'
    assert second['selected']['workspaceId'] == second['rows'][0]['workspaceId'] == 'two'
    assert first == workspace_navigation.snapshot({**state, 'selectedWorkspaceId': 'one'})
    assert second == workspace_navigation.snapshot(state)


async def test_shared_session_index_matches_parent_identity_rules(app_factory):
    from amplifier_web.browser_state import SessionIndex, direct_child
    app, rows = fixture(app_factory, count=20)
    parent, other = rows[:2]
    parent.update(nativeIdentity="same-native-id", nativeProject="project-a")
    other.update(nativeIdentity="same-native-id", nativeProject="project-b")
    rows.extend([
        {"id": "native-a", "nativeParentId": "same-native-id", "nativeProject": "project-a", "workspace": parent["workspace"]},
        {"id": "native-b", "nativeParentId": "same-native-id", "nativeProject": "project-b", "workspace": other["workspace"]},
        {"id": "explicit", "workspace": parent["workspace"], "parentId": parent["id"], "nativeParentId": "same-native-id", "nativeProject": "project-b"},
        {"id": "workspace-fallback", "nativeParentId": "same-native-id", "workspace": parent["workspace"]},
    ])
    app.state['sessions'] = rows
    index = SessionIndex(app.state)
    for owner in rows:
        assert index.children(owner) == [row for row in rows if direct_child(row, owner)]
    assert index.children(None) == []


async def test_shared_session_index_refreshes_messages_and_busy_offpage_rows(app_factory):
    app, rows = fixture(app_factory)
    target = rows[-3]
    for sequence in range(105):
        target.setdefault('messages', []).append({'id': str(sequence), 'role': 'assistant', 'via': 'text',
                                                'createdAt': sequence, 'text': 'Private notification ' + str(sequence)})
    target['status'] = 'working'
    app.state['notificationSettings'] = {'preview': False}
    app._save()
    with app.clients.bind('client-0'):
        first = app.browser_state()
        assert len(first['notificationMessages']) == 100
        assert first['notificationMessages'][0]['id'] == '5'
        assert all('text' not in item for item in first['notificationMessages'])
        assert target['id'] not in {item['id'] for item in first['sessions']}
        assert target['id'] in app.projections.sessions(app.state).active
        assert app.session_state(target['id'])['sessions'][0]['status'] == 'working'
    target['messages'].append({'id': 'latest', 'role': 'assistant', 'via': 'text', 'createdAt': 1000, 'text': 'Latest'})
    target['status'] = 'idle'
    app.state['notificationSettings']['preview'] = True
    app._save()
    with app.clients.bind('client-0'):
        latest = app.browser_state()
        assert latest['notificationMessages'][-1]['text'] == 'Latest'
        assert target['id'] not in app.projections.sessions(app.state).active


async def test_progress_reuses_navigation_but_refreshes_offpage_and_replaced_rows(app_factory, monkeypatch):
    app, rows = fixture(app_factory)
    builds = []
    original = app.directory.chats
    def counted(*args, **kwargs):
        builds.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(app.directory, 'chats', counted)
    with app.clients.bind('client-0'):
        register_shell_resources(app)
        await settled_resources(app, 'client-0')
        first = app.browser_state()
        navigation = app.projections.chats({**app.state, 'attention': app.projections.attention(app.state)})
        builds.clear()
        for index in range(3):
            rows[0]['streaming'] = f'Progress {index}'
            app.state['diagnostics']['local']['sampleCount'] = index
            app._publish()
            current = app.browser_state()
            assert 'chatNavigation' not in current
            assert current['shellResources'] == first['shellResources']
            assert app.projections.chats({**app.state, 'attention': app.projections.attention(app.state)}) == navigation
            assert current['revision'] > first['revision']
        assert builds == []
        assert app.shell.resources.queries.runner is None
        assert app.shell.resources.queries.jobs == {}
        # A same-valued replacement must not make later invalidation depend on
        # old source-object identity. The new off-page row still changes the UI.
        replacement = dict(rows[900])
        app.state['sessions'][900] = replacement
        app._save()
        app.browser_state()
        assert builds == []
        replacement.update(title='Changed off page', status='working')
        saved_revision = app.state['revision']
        app._save()  # No revision change: still must invalidate all queries.
        await settled_resources(app, 'client-0')
        fresh = app.browser_state()
        assert fresh['revision'] == saved_revision
        assert chat_resource(fresh)['revision'] > chat_resource(first)['revision']
        assert chat_resource(fresh)['value']['chatNavigation']['activityCounts']['working'] == 1
        app.state['view']['navFilter'] = 'Changed off page'
        changed = app.browser_state()
        assert 'chatNavigation' not in changed
        navigation = app.projections.chats({**app.state, 'attention': app.projections.attention(app.state)})
        assert [row['title'] for row in navigation['items']] == ['Changed off page']
        assert navigation['activityCounts']['working'] == 1
        assert builds


async def test_published_snapshot_reuse_is_detached_and_client_private(app_factory):
    from copy import deepcopy
    app, rows = fixture(app_factory, count=20)
    app.state['fixtureCatalog'] = {'items': [{'id': 'shared', 'nested': {'values': [1, 2]}}]}
    queues = []
    for index in range(2):
        with app.clients.bind(f'client-{index}'):
            queues.append(app.subscribe())
    app._publish()
    first, other = [queue.get_nowait() for queue in queues]
    original = deepcopy(first)
    assert first['fixtureCatalog'] is not other['fixtureCatalog']
    rows[0]['streaming'] = 'New progress'
    app._publish()
    second, _ = [queue.get_nowait() for queue in queues]
    assert second['fixtureCatalog'] is first['fixtureCatalog']
    assert second['sessions'] is not first['sessions']
    assert second['revision'] > first['revision']
    assert first == original
    # Nested in-place edits must detach the entire changed section, including
    # when a save does not bump revision and when two clients show this data.
    app.state['fixtureCatalog']['items'][0]['nested']['values'].append(3)
    app.clients.records['client-0']['drafts'][rows[0]['id']] = 'Updated private draft'
    app._save()
    with app.clients.bind('client-0'):
        current = app.browser_state()
    with app.clients.bind('client-1'):
        other_current = app.browser_state()
    assert current['fixtureCatalog']['items'][0]['nested']['values'] == [1, 2, 3]
    assert current['fixtureCatalog'] is not first['fixtureCatalog']
    assert first == original
    assert current['fixtureCatalog'] is not other_current['fixtureCatalog']
    assert next(row for row in current['sessions'] if row['id'] == rows[0]['id'])['draft'] == 'Updated private draft'
    assert all(row.get('draft') != 'Updated private draft' for row in other_current['sessions'])


def test_snapshot_copy_cache_keeps_only_recent_client_baselines():
    from amplifier_web.browser_state import SnapshotCopies
    cache = SnapshotCopies(limit=2)
    source = {'catalog': {'nested': [1]}}
    first = cache.detach(source, 'first')
    second = cache.detach(source, 'second')
    assert first['catalog'] is not second['catalog']
    assert cache.detach(source, 'first')['catalog'] is first['catalog']
    cache.detach(source, 'third')
    assert list(cache.frames) == ['first', 'third']
    assert cache.detach(source, 'second')['catalog'] is not second['catalog']
    source['catalog']['nested'].append(2)
    assert first['catalog']['nested'] == second['catalog']['nested'] == [1]
