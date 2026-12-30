"""Primary and participating agents on chat rows come from saved metadata only."""
import asyncio
import builtins
import json
from pathlib import Path

import pytest

from amplifier_web import chat_agents, chat_navigation
from amplifier_web.native_catalog import NativeCatalog
from amplifier_web.service import ACTION_DEFINITIONS, AppError
from amplifier_web.session_files import project_slug
from test_automatic_history import app_factory, native_session, refresh_kind  # noqa: F401
from test_chat_navigation import chat, state_fixture


def summary(record, **kwargs):
    return chat_agents.build(record, **kwargs)[0]


def worker(identity, agent, **extra):
    # The runtime's saved shape: ``sessionId`` is the root chat, ``id`` the child.
    return {'id': identity, 'sessionId': 'root', 'kind': 'session', 'name': agent, 'status': 'completed', **extra}


def child(identity, parent, agent, **extra):
    return {'id': identity, 'sessionKind': 'worker', 'parentId': parent, 'nativeParentId': parent,
            'agentName': agent, 'workspace': '/projects/one', 'workspaceId': 'one', 'title': 'Delegated', **extra}


@pytest.mark.parametrize('record,expected', [
    ({'bundle': 'work'}, {'id': 'work', 'label': 'Amplifier'}),
    ({'bundle': 'bundle:foundation'}, {'id': 'foundation', 'label': 'Foundation'}),
    ({'bundle': 'work-amp-dev'}, {'id': 'work-amp-dev', 'label': 'Work \u00b7 Amplifier development'}),
    ({'bundle': 'my-team_helper'}, {'id': 'my-team_helper', 'label': 'My Team Helper'}),
    ({'bundle': 'git+https://github.com/o/amplifier-bundle-x@main#subdirectory=bundles/research.md'},
     {'id': 'research', 'label': 'Research'}),
    ({'bundle': 'work', 'primaryAgent': {'id': 'planner', 'label': 'The Planner'}},
     {'id': 'planner', 'label': 'The Planner'}),
    ({'bundle': None, 'externalAgent': {'id': 'codex', 'label': 'Codex'}}, {'id': 'external:codex', 'label': 'Codex'}),
    ({}, None),
    ({'bundle': 'unknown'}, None),
    # A model is not an agent, and a resumable default is not a recorded bundle.
    ({'selection': {'model': 'claude-opus'}, 'model': 'claude-opus'}, None),
    ({'historyManaged': True, 'bundle': 'work'}, None),
])
def test_primary_agent_uses_only_recorded_identity(record, expected):
    assert summary(record)['primary'] == expected


def test_configured_catalog_display_name_wins():
    labels = chat_agents.catalog_labels({'registeredBundles': [
        {'name': 'foundation', 'label': 'House Foundation'}, {'name': 'plain', 'label': 'plain'}]})
    assert summary({'bundle': 'foundation'}, labels=labels)['primary']['label'] == 'House Foundation'
    assert summary({'bundle': 'plain'}, labels=labels)['primary']['label'] == 'Plain'


def test_primary_never_takes_the_global_default(tmp_path):
    state = state_fixture()
    state['settings'] = {'bundle': 'foundation', 'appBundle': 'foundation'}
    state['sessions'] = [chat('legacy')]
    row = chat_navigation.snapshot(state)['items'][0]
    assert row['agentSummary'] == {'primary': None, 'participants': [], 'participantsKnown': False,
                                   'nonDefault': False}


def test_participants_merge_children_and_workers_dedupe_count_sort_and_bound():
    state = state_fixture()
    lead = chat('lead')
    lead.update(bundle='work', workers=[
        worker('c1', 'reviewer'), worker('c2', 'Explorer'), worker('c1', 'reviewer'),
        worker('self-run', 'self'), worker('same-as-primary', 'amplifier'),
        {'id': 'job-1', 'kind': 'job', 'name': 'never-started', 'sessionId': 'root'}])
    lead['agentConfigs'] = {'available-only': {}}
    state['sessions'] = [lead, child('c2', 'lead', 'explorer'), child('c3', 'lead', 'explorer'),
                         child('c4', 'lead', 'zen-architect'), child('other', 'elsewhere', 'stranger'),
                         child('internal', 'lead', 'hidden', sessionKind='internal')]
    result = chat_navigation.snapshot(state)['items'][0]['agentSummary']
    assert result == {
        'primary': {'id': 'work', 'label': 'Amplifier'},
        'participants': [{'id': 'Explorer', 'label': 'Explorer', 'count': 2},
                         {'id': 'reviewer', 'label': 'Reviewer', 'count': 1},
                         {'id': 'zen-architect', 'label': 'Zen Architect', 'count': 1}],
        'participantsKnown': True, 'nonDefault': True}

    many = summary({'bundle': 'work', 'workers': [worker(f'r{i}', f'agent-{i:02}') for i in range(30)]})
    assert len(many['participants']) == chat_agents.MAX_PARTICIPANTS == 20
    assert [row['label'] for row in many['participants'][:2]] == ['Agent 00', 'Agent 01']


def test_colliding_labels_stay_distinct_for_the_client():
    result = summary({'bundle': 'work', 'workers': [worker('a', 'explorer'), worker('b', 'foundation:explorer')]})
    assert [row['label'] for row in result['participants']] == ['explorer', 'foundation:explorer']


def test_external_room_lists_only_agents_that_ran():
    result = summary({'externalAgent': {'label': 'Codex, Claude, Idle', 'participants': [
        {'id': 'codex', 'label': 'Codex', 'status': 'idle', 'sessionId': 'native-1'},
        {'id': 'claude', 'label': 'Claude', 'status': 'working'},
        {'id': 'idle', 'label': 'Idle Agent', 'status': 'idle'}]}})
    assert result['primary'] is None
    assert [row['id'] for row in result['participants']] == ['external:claude', 'external:codex']
    assert result['nonDefault'] is True


@pytest.mark.parametrize('record,known', [
    # A recorded bundle alone is no evidence that delegations were captured.
    ({'bundle': 'work'}, False),
    ({'bundle': 'work', 'workers': []}, False),
    ({'bundle': 'work', 'agentRoster': []}, True),
    ({}, False),
    ({'bundle': 'work', 'agentRoster': [], 'historyReadOnlyReason': 'This chat is read only.'}, False),
    ({'bundle': 'work', 'agentRoster': [], 'nativeAvailable': False}, False),
    ({'workers': [worker('a', 'Worker')]}, False),
    ({'historyReadOnlyReason': 'Read only.', 'workers': [worker('a', 'reviewer')]}, True),
])
def test_unknown_participant_history_is_reported_honestly(record, known):
    assert summary(record)['participantsKnown'] is known


@pytest.fixture
def forbid_transcript_reads(monkeypatch):
    """Arm after discovery: any later open of conversation content fails."""
    def arm():
        names = {'transcript.jsonl', 'transcript.jsonl.backup', 'events.jsonl'}

        def guard(real):
            def opened(file, *args, **kwargs):
                if isinstance(file, (str, Path)) and Path(file).name in names:
                    raise AssertionError(f'Conversation content was opened: {file}')
                return real(file, *args, **kwargs)
            return opened

        def refuse(*args, **kwargs):
            raise AssertionError('Conversation content was read')

        monkeypatch.setattr(Path, 'open', guard(Path.open))
        monkeypatch.setattr(builtins, 'open', guard(builtins.open))
        monkeypatch.setattr('amplifier_web.automatic_history.read_transcript', refuse)
        monkeypatch.setattr('amplifier_foundation.session.history.SessionHistoryStore.load', refuse, raising=False)
    return arm


def saved_library(tmp_path):
    workspace = tmp_path / 'cli-project'
    native_session(workspace, 'lead', metadata={'name': 'Release planning', 'bundle': 'bundle:foundation'})
    native_session(workspace, 'lead-1', metadata={'name': 'Delegated one', 'parent_id': 'lead', 'agent_name': 'explorer'})
    native_session(workspace, 'lead-2', metadata={'name': 'Delegated two', 'parent_id': 'lead', 'agent_name': 'explorer'})
    native_session(workspace, 'lead-3', metadata={'name': 'Delegated three', 'parent_id': 'lead', 'agent_name': 'reviewer'})
    native_session(workspace, 'quiet', metadata={'name': 'Quiet notes', 'bundle': 'bundle:work'})
    native_session(workspace, 'legacy', metadata={'name': 'Old notes', 'bundle': None})


EXPECTED_LEAD = {
    'primary': {'id': 'foundation', 'label': 'Foundation'},
    'participants': [{'id': 'explorer', 'label': 'Explorer', 'count': 2},
                     {'id': 'reviewer', 'label': 'Reviewer', 'count': 1}],
    'participantsKnown': True, 'nonDefault': True}


async def discovered(app_factory, tmp_path):
    saved_library(tmp_path)
    app = app_factory()
    for identity in ('lead', 'quiet', 'legacy', 'lead-3'):
        await refresh_kind(app, identity, 'worker' if identity == 'lead-3' else 'root')
    app.state['sharedHistory']['loading'] = False
    return app


def page(app, **view):
    state = {**app.state, 'view': {**app.state['view'], 'navChatScope': 'all', 'navAge': 'all', **view}}
    return app.projections.chats(state, section='search')


def titles(result):
    return sorted(row['title'] for row in result['items'])


async def test_catalog_and_search_never_open_transcripts(app_factory, tmp_path, forbid_transcript_reads):
    app = await discovered(app_factory, tmp_path)
    forbid_transcript_reads()
    with pytest.raises(AssertionError):
        (next(Path(tmp_path).rglob('transcript.jsonl'))).open()

    rows = {row['title']: row['agentSummary'] for row in page(app)['items']}
    assert rows['Release planning'] == EXPECTED_LEAD
    assert rows['Quiet notes'] == {'primary': {'id': 'work', 'label': 'Amplifier'}, 'participants': [],
                                   'participantsKnown': False, 'nonDefault': False}
    assert rows['Old notes'] == {'primary': None, 'participants': [], 'participantsKnown': False,
                                 'nonDefault': False}

    assert titles(page(app, navFilter='review')) == ['Release planning']
    assert titles(page(app, navFilter='Foundation')) == ['Release planning']
    filtered = page(app, navAgentFilter='  EXPLORER ')
    assert filtered['scope']['agentFilter'] == 'EXPLORER'
    assert titles(filtered) == ['Release planning'] and filtered['total'] == 1
    assert titles(page(app, navAgentFilter='amplifier')) == ['Quiet notes']
    assert titles(page(app, navAgentFilter='explor')) == []
    assert 'agentFilter' not in page(app, navAgentFilter='   ')['scope']

    browsed = (await app.dispatch('chats.search', {'agent': 'Reviewer', 'scope': 'all'}))['result']
    assert [(row['title'], row['matchKind']) for row in browsed['items']] == [('Release planning', 'agent')]
    assert browsed['agent'] == 'Reviewer' and browsed['items'][0]['agentSummary'] == EXPECTED_LEAD
    both = (await app.dispatch('chats.search', {'query': 'notes', 'agent': 'work', 'scope': 'all'}))['result']
    assert [row['title'] for row in both['items']] == ['Quiet notes']
    titled = (await app.dispatch('chats.search', {'query': 'notes', 'scope': 'all'}))['result']
    assert {row['title']: row['agentSummary']['primary'] for row in titled['items']} == {
        'Quiet notes': {'id': 'work', 'label': 'Amplifier'}, 'Old notes': None}
    with_children = (await app.dispatch('chats.search', {
        'agent': 'explorer', 'scope': 'all', 'includeChildren': True}))['result']
    assert sorted(row['title'] for row in with_children['items']) == [
        'Delegated one', 'Delegated two', 'Release planning']


async def test_browser_rows_and_session_state_carry_the_summary(app_factory, tmp_path, forbid_transcript_reads):
    app = await discovered(app_factory, tmp_path)
    lead = next(row for row in page(app)['items'] if row['title'] == 'Release planning')
    await app.dispatch('session.select', {'id': lead['id']})  # Opening a chat reads its history.
    owner = app._session(lead['id'])
    forbid_transcript_reads()
    app._publish_full(reason='Recompute the frame with content reads refused')
    state = app.browser_state()
    selected = next(row for row in state['sessions'] if row['id'] == owner['id'])
    assert selected['agentSummary'] == EXPECTED_LEAD
    assert 'agentRoster' not in selected
    assert app.session_state(owner['id'])['sessions'][0]['agentSummary'] == EXPECTED_LEAD
    overview = await app.app_bridge('get_state', {}, owner['id'])
    assert overview['session']['agentSummary'] == EXPECTED_LEAD
    pointer = overview['session']['$statePath'] + '/agentSummary'
    read = await app.app_bridge('get_state', {'path': pointer + '/participants/0/count'}, owner['id'])
    assert read['value'] == 2


async def test_cached_rows_without_agent_names_are_backfilled(app_factory, tmp_path, forbid_transcript_reads):
    app = await discovered(app_factory, tmp_path)
    catalog = app.history.index._catalog
    with catalog.connect() as db:
        db.execute("UPDATE native_rows SET value=json_remove(value,'$.agentName')")
        db.execute('DELETE FROM native_row_facts')
    forbid_transcript_reads()
    NativeCatalog(catalog.path, catalog.home)
    with catalog.connect() as db:
        names = dict(db.execute("SELECT identity,json_extract(value,'$.agentName') FROM native_rows"))
    assert (names['lead-1'], names['lead-3'], names['lead'], names['quiet']) == ('explorer', 'reviewer', None, None)


@pytest.fixture
async def app(app_factory):
    service = app_factory()
    yield service


def add_chat(app, identity, **fields):
    workspace = app.state['workspaces'][0]
    row = {**chat(identity), 'workspace': workspace['path'], 'workspaceId': workspace['id'], 'messages': [],
           'workers': [], 'approvals': [], **fields}
    app.state['sessions'].append(row)
    return row


async def test_live_worker_events_are_retained_for_list_queries(app):
    row = add_chat(app, 'live', bundle='work')
    for identity, agent in (('child-a', 'explorer'), ('child-b', 'explorer')):
        await app.on_runtime_event('worker.updated', {
            'sessionId': 'live', 'id': identity, 'kind': 'session', 'name': agent, 'status': 'running'})
    assert sorted(row['agentRoster']) == [['child-a', 'explorer'], ['child-b', 'explorer']]
    app._publish_full(reason='test')
    row['workers'] = []  # A retired body does not erase who ran.
    result = page(app)['items']
    assert next(item for item in result if item['id'] == 'live')['agentSummary']['participants'] == [
        {'id': 'explorer', 'label': 'Explorer', 'count': 2}]


async def test_cached_directory_page_follows_new_participants(app):
    row = add_chat(app, 'live', bundle='work')
    app._publish_full(reason='test')
    assert page(app, navAgentFilter='explorer')['total'] == 0
    row['workers'] = [worker('child-a', 'explorer')]
    app._publish_full(reason='test')
    assert page(app, navAgentFilter='explorer')['total'] == 1


async def test_view_update_accepts_clears_and_rejects_agent_filter(app):
    for value in ('Codex', '  Codex  ', '', 'x' * 200):
        await app.dispatch('view.update', {'patch': {'navAgentFilter': value}})
        assert app.state['view']['navAgentFilter'] == value
    await app.dispatch('view.update', {'patch': {'navRecentView': {'navAgentFilter': 'Codex', 'navSort': 'name'}}})
    assert app.state['view']['navRecentView'] == {'navAgentFilter': 'Codex', 'navSort': 'name'}
    for patch in ({'navAgentFilter': 'x' * 201}, {'navAgentFilter': None}, {'navAgentFilter': 7},
                  {'navRecentView': {'navAgentFilter': ['Codex']}},
                  {'navChatPage': {'index': 0, 'mode': 'all', 'filter': '', 'agentFilter': 5}}):
        with pytest.raises(AppError):
            await app.dispatch('view.update', {'patch': patch})
    assert app.state['view']['navRecentView'] == {'navAgentFilter': 'Codex', 'navSort': 'name'}


async def test_shell_module_round_trips_agent_filter_and_scope(app):
    add_chat(app, 'with-codex', bundle='work', workers=[worker('c', 'codex')])
    add_chat(app, 'plain', bundle='work')
    app._publish_full(reason='test')
    app.clients.attach('browser-one')

    async def update(patch):
        await app.dispatch('shell.view.update', {'clientId': 'browser-one', 'instanceId': 'chats', 'patch': patch},
                           origin='agent')
        return app.shell.inspect('browser-one', snapshots=True)['snapshots']['chats']

    snapshot = await update({'navRecentView': {'navAgentFilter': ' Codex '}})
    sidebar = snapshot['sidebarNavigation']
    assert sidebar['recentView']['navAgentFilter'] == ' Codex '
    assert sidebar['search']['scope']['agentFilter'] == 'Codex'
    assert [row['id'] for row in sidebar['search']['items']] == ['with-codex']
    assert sidebar['search']['items'][0]['agentSummary']['participants'][0]['id'] == 'codex'
    cleared = (await update({'navRecentView': {'navAgentFilter': ''}}))['sidebarNavigation']
    assert cleared['recentView']['navAgentFilter'] == ''
    assert 'agentFilter' not in cleared['search']['scope'] and cleared['search']['total'] == 2
    top = await update({'navAgentFilter': 'codex'})
    assert top['chatNavigation']['scope']['agentFilter'] == 'codex'
    assert [row['id'] for row in top['chatNavigation']['items']] == ['with-codex']


async def test_chats_search_agent_schema_and_validation(app):
    spec = ACTION_DEFINITIONS['chats.search'][1]
    assert spec['properties']['agent']['maxLength'] == 200
    for args in ({}, {'agent': '   '}, {'agent': 'x' * 201}, {'query': 'a', 'agent': 3}):
        with pytest.raises((AppError, ValueError)):
            await app.dispatch('chats.search', args)


def test_summary_is_json_safe_and_complete():
    result = summary({'bundle': 'work'})
    assert set(json.loads(json.dumps(result))) == {'primary', 'participants', 'participantsKnown', 'nonDefault'}


async def test_app_owned_chat_saved_before_the_roster_finds_its_indexed_children(app_factory, tmp_path,
                                                                                 forbid_transcript_reads):
    app = app_factory()
    await app.dispatch('session.create', {'title': 'Existing app chat'})
    owner = app._session()
    owner.pop('agentRoster')  # A record saved before delegations were tracked.
    assert not owner.get('historyManaged')
    # The host saves a delegated child into the shared store under its parent.
    native_session(Path(owner['workspace']), owner['id'] + '-child',
                   metadata={'parent_id': owner['id'], 'agent_name': 'explorer'})
    await refresh_kind(app, owner['id'] + '-child', 'worker')
    forbid_transcript_reads()
    row = next(item for item in page(app)['items'] if item['id'] == owner['id'])
    assert row['agentSummary']['participants'] == [{'id': 'explorer', 'label': 'Explorer', 'count': 1}]


async def test_only_tracked_chats_report_zero_participants(app_factory, forbid_transcript_reads):
    app = app_factory()
    await app.dispatch('session.create', {'title': 'Tracked chat'})
    tracked = app._session()
    # Saved before delegation tracking: a bundle and writable history, no evidence.
    add_chat(app, 'legacy', bundle='work')
    app._publish_full(reason='test')
    forbid_transcript_reads()
    rows = {row['id']: row['agentSummary'] for row in page(app)['items']}
    assert rows['legacy']['primary'] == {'id': 'work', 'label': 'Amplifier'}
    assert rows['legacy']['participants'] == [] and rows['legacy']['participantsKnown'] is False
    assert rows[tracked['id']]['participants'] == [] and rows[tracked['id']]['participantsKnown'] is True
    found = (await app.dispatch('chats.search', {'agent': 'work', 'scope': 'all'}))['result']['items']
    assert {row['sessionId']: row['agentSummary']['participantsKnown'] for row in found} == {
        'legacy': False, tracked['id']: True}


async def test_saved_roster_is_bounded_and_keeps_every_agent_name(app):
    workers = [worker(f'run-{i}', 'explorer') for i in range(chat_agents.MAX_ROSTER + 500)]
    workers.append(worker('last', 'reviewer'))
    saved = chat_agents.roster(workers)
    assert len(saved) == chat_agents.MAX_ROSTER and ['last', 'reviewer'] in saved
    row = add_chat(app, 'busy', bundle='work')
    for item in workers[-chat_agents.MAX_ROSTER - 2:]:
        await app.on_runtime_event('worker.updated', {**item, 'sessionId': 'busy'})
    assert len(row['agentRoster']) == chat_agents.MAX_ROSTER
    app._publish_full(reason='test')
    row['workers'] = []
    found = next(item for item in page(app)['items'] if item['id'] == 'busy')
    assert [entry['id'] for entry in found['agentSummary']['participants']] == ['explorer', 'reviewer']


def remove_child(app, workspace, identity, how):
    """Suppress one child as history cleanup (hidden) or a deletion receipt does."""
    project = project_slug(workspace)
    if how == 'hidden':
        app.history.hide_session({'id': identity, 'nativeIdentity': identity, 'nativeProject': project,
                                  'workspace': str(workspace)})
    else:
        app.db.execute("INSERT INTO managed_deletions VALUES (?,?,'done',?)", (identity, 'receipt', json.dumps(
            {'id': identity, 'ids': [identity], 'project': project, 'workspace': str(workspace),
             'preserveWorkspace': True})))
        app.db.commit()
    app._publish_full(reason='test')


async def agent_matches(app, agent):
    filtered = page(app, navAgentFilter=agent)['items']
    searched = (await app.dispatch('chats.search', {'agent': agent, 'scope': 'all'}))['result']['items']
    typed = page(app, navFilter=agent)['items']
    return ([row['id'] for row in filtered], [row['sessionId'] for row in searched], [row['id'] for row in typed])


@pytest.mark.parametrize('how', ['hidden', 'deleted'])
async def test_removed_child_of_a_saved_chat_no_longer_names_its_agent(app_factory, tmp_path, how):
    app = await discovered(app_factory, tmp_path)
    lead = next(row for row in page(app)['items'] if row['title'] == 'Release planning')['id']
    assert await agent_matches(app, 'reviewer') == ([lead], [lead], [lead])
    remove_child(app, tmp_path / 'cli-project', 'lead-3', how)
    row = next(item for item in page(app)['items'] if item['id'] == lead)
    assert row['agentSummary']['participants'] == [{'id': 'explorer', 'label': 'Explorer', 'count': 2}]
    assert await agent_matches(app, 'reviewer') == ([], [], [])
    assert (await agent_matches(app, 'explorer'))[:2] == ([lead], [lead])


@pytest.mark.parametrize('indexed', [True, False])
@pytest.mark.parametrize('how', ['hidden', 'deleted'])
async def test_removed_child_is_dropped_from_the_saved_roster_too(app_factory, how, indexed):
    app = app_factory()
    await app.dispatch('session.create', {'title': 'Delegating chat'})
    owner = app._session()
    identity = owner['id'] + '-child'
    await app.on_runtime_event('worker.updated', {
        'sessionId': owner['id'], 'id': identity, 'kind': 'session', 'name': 'explorer', 'status': 'completed'})
    if indexed:
        native_session(Path(owner['workspace']), identity,
                       metadata={'parent_id': owner['id'], 'agent_name': 'explorer'})
        await refresh_kind(app, identity, 'worker')
    app._publish_full(reason='test')
    assert await agent_matches(app, 'explorer') == ([owner['id']], [owner['id']], [owner['id']])
    remove_child(app, owner['workspace'], identity, how)
    assert [run for run, _ in owner['agentRoster']] == [identity]  # The saved evidence remains.
    row = next(item for item in page(app)['items'] if item['id'] == owner['id'])
    assert row['agentSummary']['participants'] == [] and row['agentSummary']['participantsKnown'] is True
    assert await agent_matches(app, 'explorer') == ([], [], [])
    assert app.session_state(owner['id'])['sessions'][0]['agentSummary']['participants'] == []


@pytest.mark.parametrize('args', [{'agent': 'explorer'}, {'query': 'Delegating'}])
async def test_search_returns_the_summary_of_its_authorized_snapshot(app, monkeypatch, args):
    row = add_chat(app, 'owner', title='Delegating chat', bundle='work', workers=[worker('a', 'explorer')])
    app._publish_full(reason='test')
    loop = asyncio.get_running_loop()
    changed = []

    async def change():
        row['workers'] = [worker('b', 'reviewer')]
        row['agentRoster'] = [['b', 'reviewer']]
        app._publish_full(reason='Changed after the search was authorized')
        changed.append(True)

    def message_times(pairs):
        asyncio.run_coroutine_threadsafe(change(), loop).result(timeout=10)
        return {}

    monkeypatch.setattr(app.recall, 'message_times', message_times)
    found = (await app.dispatch('chats.search', {**args, 'scope': 'all'}))['result']['items']
    assert changed and [item['sessionId'] for item in found] == ['owner']
    assert found[0]['agentSummary']['participants'] == [{'id': 'explorer', 'label': 'Explorer', 'count': 1}]
    assert page(app, navAgentFilter='explorer')['total'] == 0  # The change itself is live.


async def test_search_by_agent_derives_summaries_once(app, monkeypatch):
    add_chat(app, 'owner', bundle='work', workers=[worker('a', 'explorer')])
    app._publish_full(reason='test')
    real, calls = chat_agents.directory_summaries, []

    def counted(*args, **kwargs):
        calls.append(True)
        return real(*args, **kwargs)

    monkeypatch.setattr(chat_agents, 'directory_summaries', counted)
    found = (await app.dispatch('chats.search', {'agent': 'explorer', 'scope': 'all'}))['result']
    assert found['total'] == 1 and len(calls) == 1


def test_roster_cap_prioritizes_named_agents_over_unnamed_runs():
    workers = [
        {'id': 'unnamed-0', 'kind': 'session'},
        *[worker(f'run-{i}', f'agent-{i}') for i in range(chat_agents.MAX_ROSTER)],
    ]
    capped = chat_agents.roster(workers)
    assert len(capped) == chat_agents.MAX_ROSTER
    names = {name for _, name in capped}
    assert None not in names
    assert len(names) == chat_agents.MAX_ROSTER


async def test_shadowed_native_child_uses_effective_row_parent_and_agent(app_factory, tmp_path):
    # A visible local worker shadowing a native row with the same (project, native_id)
    # must contribute only its effective parent and agent name, never the shadowed native row.
    app = await discovered(app_factory, tmp_path)
    lead = next(row for row in page(app)['items'] if row['title'] == 'Release planning')
    quiet = next(row for row in page(app)['items'] if row['title'] == 'Quiet notes')
    project = app._session(lead['id'])['nativeProject'] if lead['id'] in {s['id'] for s in app.state['sessions']} else None
    if project is None:
        await app.dispatch('session.select', {'id': lead['id']})
        project = app._session(lead['id'])['nativeProject']
    await app.dispatch('session.select', {'id': quiet['id']})
    quiet_row = app._session(quiet['id'])
    # Shadow native child 'lead-3' (reviewer under 'lead') with an active local worker
    # belonging to 'quiet' with agentName 'effective-agent'.
    app.state['sessions'].append({
        **chat('shadow-local-child'),
        'workspace': quiet_row['workspace'],
        'workspaceId': quiet_row['workspaceId'],
        'parentId': quiet_row['id'],
        'nativeParentId': quiet_row.get('nativeIdentity') or 'quiet',
        'nativeProject': project,
        'nativeIdentity': 'lead-3',
        'sessionKind': 'worker',
        'agentName': 'effective-agent',
        'messages': [],
        'workers': [],
        'approvals': [],
    })
    app._publish_full(reason='shadow-child')
    lead_after = next(row for row in page(app)['items'] if row['id'] == lead['id'])
    quiet_after = next(row for row in page(app)['items'] if row['id'] == quiet['id'])
    assert 'reviewer' not in [p['id'] for p in lead_after['agentSummary']['participants']]
    assert [p['id'] for p in quiet_after['agentSummary']['participants']] == ['effective-agent']
