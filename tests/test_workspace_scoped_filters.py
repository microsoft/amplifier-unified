"""Workspace count filtering and local per-view filter overrides."""
import pytest

from amplifier_web import chat_navigation, history_directory_query
from amplifier_web.adaptive_work import work_home, work_home_inputs
from amplifier_web.chat_navigation import view_patch
from amplifier_web.history_directory_query import workspace_counts
from amplifier_web.shell_resources import scope_for
from amplifier_web.workspace_navigation import _index, snapshot
from test_chat_navigation import chat
from test_shell_modules import service, settled_resources


def test_local_filter_override_validation():
    view_patch({'workHomeFilters': None})
    view_patch({'workHomeFilters': {'navAge': '30d'}})
    view_patch({'workHomeFilters': {'navAge': '30d', 'navShowAgentCreated': True, 'navHidePinned': False}})
    view_patch({'navWorkspaceFilters': None})
    view_patch({'navWorkspaceFilters': {'navShowAgentCreated': True}})
    view_patch({'navWorkspaceFilters': {'navAge': 'all', 'navShowAgentCreated': True}})
    view_patch({'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {},
                                       'filters': {'navAge': '14d', 'navShowAgentCreated': True, 'navHidePinned': False}}})
    view_patch({'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {}, 'filters': None}})
    for bad in (
        {'workHomeFilters': {}},
        {'workHomeFilters': []},
        {'workHomeFilters': {'navAge': 'invalid'}},
        {'workHomeFilters': {'navFilter': 'x'}},
        {'navWorkspaceFilters': {}},
        {'navWorkspaceFilters': {'navHidePinned': True}},
        {'navWorkspaceFilters': {'navAge': 'nope'}},
        {'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {}, 'filters': {}}},
        {'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {}, 'filters': {'unknown': 1}}},
    ):
        with pytest.raises(ValueError):
            view_patch(bad)


async def test_workspace_counts_honor_age_and_agent_created_while_counting_pinned(service, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now)
    monkeypatch.setattr(history_directory_query, 'list_clock', lambda: now)
    evidence = {'creatorSessionId': 'creator', 'requestId': 'req-1'}
    ws_path = service.state['workspaces'][0]['path']
    service.state['sessions'] = [
        chat('fresh-human', recent=now - 60, workspace='one'),
        chat('fresh-agent-err', recent=now - 120, workspace='one', status='error', collaboration=evidence),
        chat('old-human-err', recent=now - 30 * 86400, workspace='one', status='error'),
        chat('old-pinned-idle', recent=now - 30 * 86400, workspace='one'),
        chat('archived-pinned-err', recent=now - 30, workspace='one', status='error'),
    ]
    for row in service.state['sessions']:
        row.update(workspace=ws_path, messages=[])
    service.state['pinnedSessionIds'] = ['old-pinned-idle', 'archived-pinned-err']
    service.state['conversationOrganization'] = {'archived': {'archived-pinned-err': now}, 'collections': []}
    service.state['view'].update(navAge='7d', navShowAgentCreated=False, navHidePinned=True)
    service._save_changes(
        sessions={row['id'] for row in service.state['sessions']},
        globals={'pinnedSessionIds', 'conversationOrganization'},
    )
    service.projections.invalidate()

    # SQL and in-memory agree: fresh-human + old-pinned-idle counted; agent error, old unpinned error,
    # and archived pinned error are all excluded, and navHidePinned never hides pinned chats from workspaces.
    sql_counts = workspace_counts(service.directory, service.state)[ws_path]
    mem_row = next(row for row in snapshot(service.state)['rows'] if row['workspaceId'] == 'one')
    assert sql_counts['chatCount'] == mem_row['chatCount'] == 2
    assert sql_counts['activityCounts']['attention'] == mem_row['activityCounts']['attention'] == 0

    # Enabling navShowAgentCreated reveals fresh-agent-err in workspace counts & attention badge.
    shown = {**service.state, 'view': {**service.state['view'], 'navShowAgentCreated': True}}
    sql_shown = workspace_counts(service.directory, shown)[ws_path]
    mem_shown = next(row for row in snapshot(shown)['rows'] if row['workspaceId'] == 'one')
    assert sql_shown['chatCount'] == mem_shown['chatCount'] == 3
    assert sql_shown['activityCounts']['attention'] == mem_shown['activityCounts']['attention'] == 1

    # Widening navAge to 'all' also includes old-human-err (still excluding archived-pinned-err).
    widened = {**shown, 'view': {**shown['view'], 'navAge': 'all'}}
    sql_all = workspace_counts(service.directory, widened)[ws_path]
    mem_all = next(row for row in snapshot(widened)['rows'] if row['workspaceId'] == 'one')
    assert sql_all['chatCount'] == mem_all['chatCount'] == 4
    assert sql_all['activityCounts']['attention'] == mem_all['activityCounts']['attention'] == 2
    assert _index(widened, aggregates=workspace_counts(service.directory, widened)) == _index(widened)


async def test_agent_created_provenance_change_invalidates_warm_workspace_aggregates_without_title_churn(service, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now)
    monkeypatch.setattr(history_directory_query, 'list_clock', lambda: now)
    ws_path = service.state['workspaces'][0]['path']
    service.state['sessions'] = [
        chat('human-a', recent=now - 60, workspace='one', status='error'),
        chat('human-b', recent=now - 120, workspace='one'),
    ]
    for row in service.state['sessions']:
        row.update(workspace=ws_path, messages=[])
    service.state['pinnedWorkspaceIds'] = ['one']
    service.state['pinnedItemIds'] = ['workspace:one']
    service.state['view'].update(navAge='all', navShowAgentCreated=False)
    service._save_changes(sessions={'human-a', 'human-b'}, globals={'pinnedWorkspaceIds', 'pinnedItemIds'})
    service.projections.invalidate()

    # Warm the workspace cache; title-only change must NOT bump workspace_revision.
    before_ws = service.projections.workspaces(service.state)
    before_rev = service.directory.workspace_revision
    assert next(r for r in before_ws['rows'] if r['workspaceId'] == 'one')['activityCounts']['attention'] == 1
    service.state['sessions'][0]['title'] = 'Renamed without provenance change'
    service._publish_changes(sessions={'human-a'})
    assert service.directory.workspace_revision == before_rev

    # Changing collaboration provenance to agent-created MUST invalidate workspace_revision and warm aggregates.
    service.state['sessions'][0]['collaboration'] = {'creatorSessionId': 'human-b', 'requestId': 'req-prov'}
    service._publish_changes(sessions={'human-a'})
    assert service.directory.workspace_revision != before_rev
    after_ws = service.projections.workspaces(service.state)
    after_shortcuts = service.projections.workspace_shortcuts(service.state)
    after_pinned = service.projections.pinned_navigation(service.state)
    row_exp = next(r for r in after_ws['rows'] if r['workspaceId'] == 'one')
    row_sc = next(r for r in after_shortcuts if r['workspaceId'] == 'one')
    row_pin = next(i['row'] for i in after_pinned['items'] if i['kind'] == 'workspace' and i['row']['workspaceId'] == 'one')
    assert row_exp['chatCount'] == row_sc['chatCount'] == row_pin['chatCount'] == 1
    assert row_exp['activityCounts']['attention'] == row_sc['activityCounts']['attention'] == row_pin['activityCounts']['attention'] == 0


async def test_local_overrides_scope_independently_through_shell_resources_and_clock_expiry(service, monkeypatch):
    now = [1_800_000_000]
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now[0])
    monkeypatch.setattr(history_directory_query, 'list_clock', lambda: now[0])
    evidence = {'creatorSessionId': 'creator', 'requestId': 'req-1'}
    ws_path = service.state['workspaces'][0]['path']
    service.state['sessions'] = [
        chat('fresh-human', recent=now[0] - 86400, workspace='one'),
        chat('fresh-agent-err', recent=now[0] - 120, workspace='one', status='error', collaboration=evidence),
        chat('old-human', recent=now[0] - 30 * 86400, workspace='one'),
    ]
    for row in service.state['sessions']:
        row.update(workspace=ws_path, messages=[])
    service.state['pinnedWorkspaceIds'] = ['one']
    service.state['pinnedItemIds'] = ['workspace:one']
    service._save_changes(
        sessions={row['id'] for row in service.state['sessions']},
        globals={'pinnedWorkspaceIds', 'pinnedItemIds'},
    )
    service.projections.invalidate()

    client = service.clients.attach('scoped-filters', kind='web')
    client.update(selectedSessionId='fresh-human', selectedWorkspaceId='one')
    with service.clients.bind('scoped-filters'):
        await service.dispatch('view.update', {'patch': {
            'navAge': '24h', 'navShowAgentCreated': False, 'navHidePinned': False,
            'workSurface': 'workspaces',
        }})
        owner = service.shell.resources
        owner.register('scoped-filters', 1, ['workspaceExplorer', 'workspaceShortcuts', 'pinnedNavigation'],
                       scope_for(service.state))
        first = await settled_resources(service, 'scoped-filters')
        explorer = first['instances']['workspaces']['resources']['workspaceExplorer']['value']['workspaceExplorer']
        pinned = first['instances']['chats']['resources']['pinnedNavigation']['value']['pinnedNavigation']
        row_exp = next(r for r in explorer['rows'] if r['workspaceId'] == 'one')
        row_pin = next(i['row'] for i in pinned['items'] if i['kind'] == 'workspace' and i['row']['workspaceId'] == 'one')
        assert explorer['filters'] == {'age': '24h', 'showAgentCreated': False, 'local': False}
        assert row_exp['chatCount'] == 1 and row_exp['activityCounts']['attention'] == 0
        assert row_pin['chatCount'] == 1 and row_pin['activityCounts']['attention'] == 0

        # Local override on All workspaces affects workspaceExplorer & complete get_state(), NOT pinned badge!
        await service.dispatch('view.update', {'patch': {
            'navWorkspaceFilters': {'navAge': 'all', 'navShowAgentCreated': True},
        }})
        local_frame = await settled_resources(service, 'scoped-filters')
        exp_local = local_frame['instances']['workspaces']['resources']['workspaceExplorer']['value']['workspaceExplorer']
        pin_after = local_frame['instances']['chats']['resources']['pinnedNavigation']['value']['pinnedNavigation']
        row_exp_local = next(r for r in exp_local['rows'] if r['workspaceId'] == 'one')
        row_pin_after = next(i['row'] for i in pin_after['items'] if i['kind'] == 'workspace' and i['row']['workspaceId'] == 'one')
        assert exp_local['filters'] == {'age': 'all', 'showAgentCreated': True, 'local': True}
        assert row_exp_local['chatCount'] == 3 and row_exp_local['activityCounts']['attention'] == 1
        assert row_pin_after['chatCount'] == 1 and row_pin_after['activityCounts']['attention'] == 0
        complete_exp = service.get_state()['workspaceExplorer']
        assert complete_exp['filters'] == {'age': 'all', 'showAgentCreated': True, 'local': True}
        assert next(r for r in complete_exp['rows'] if r['workspaceId'] == 'one')['chatCount'] == 3

        # Advancing clock past 24h expires fresh-human on pinned badge while All workspaces local 'all' stays 3.
        now[0] += 60
        expired_frame = await settled_resources(service, 'scoped-filters')
        exp_still = expired_frame['instances']['workspaces']['resources']['workspaceExplorer']['value']['workspaceExplorer']
        pin_expired = expired_frame['instances']['chats']['resources']['pinnedNavigation']['value']['pinnedNavigation']
        assert next(r for r in exp_still['rows'] if r['workspaceId'] == 'one')['chatCount'] == 3
        assert next(i['row'] for i in pin_expired['items'] if i['kind'] == 'workspace' and i['row']['workspaceId'] == 'one')['chatCount'] == 0

        # Clearing navWorkspaceFilters returns All workspaces to global (now 0 after 24h expiry).
        await service.dispatch('view.update', {'patch': {'navWorkspaceFilters': None}})
        reset_frame = await settled_resources(service, 'scoped-filters')
        exp_reset = reset_frame['instances']['workspaces']['resources']['workspaceExplorer']['value']['workspaceExplorer']
        assert exp_reset['filters'] == {'age': '24h', 'showAgentCreated': False, 'local': False}
        assert next(r for r in exp_reset['rows'] if r['workspaceId'] == 'one')['chatCount'] == 0

        # Home local override affects Home workHome only, not Workspace chats.
        await service.dispatch('view.update', {'patch': {
            'navAge': '7d',
            'workSurface': 'home',
            'workHomeFilters': {'navAge': 'all', 'navShowAgentCreated': True, 'navHidePinned': False},
        }})
        home_local = work_home(service, service.state)
        assert home_local['localFilters'] is True and home_local['age'] == 'all' and home_local['showAgentCreated'] is True
        assert {row['id'] for row in home_local['items']} == {'fresh-human', 'fresh-agent-err', 'old-human'}

        # Individual workspace chats inherit global (ignoring Home's workHomeFilters) unless its own filters are set.
        await service.dispatch('view.update', {'patch': {
            'workSurface': 'workspace', 'workWorkspaceId': 'one',
            'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {}},
        }})
        ws_state, ws_pin = work_home_inputs(service.state, workspace_chats=True)
        ws_inherited = work_home(service, ws_state, pinned_workspace_id=ws_pin)
        assert ws_inherited['localFilters'] is False and ws_inherited['age'] == '7d' and ws_inherited['showAgentCreated'] is False
        assert {row['id'] for row in ws_inherited['items']} == {'fresh-human'}

        # Setting local filters on this individual workspace affects only it.
        await service.dispatch('view.update', {'patch': {
            'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {},
                                   'filters': {'navAge': '7d', 'navShowAgentCreated': True, 'navHidePinned': False}},
        }})
        ws_state2, ws_pin2 = work_home_inputs(service.state, workspace_chats=True)
        ws_local = work_home(service, ws_state2, pinned_workspace_id=ws_pin2)
        assert ws_local['localFilters'] is True and ws_local['showAgentCreated'] is True
        assert {row['id'] for row in ws_local['items']} == {'fresh-human', 'fresh-agent-err'}
