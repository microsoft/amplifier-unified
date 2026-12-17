"""Workspace count filtering and local per-view filter overrides."""
import pytest

from amplifier_web import chat_navigation, history_directory_query
from amplifier_web.adaptive_work import work_home, work_home_inputs
from amplifier_web.chat_navigation import view_patch
from amplifier_web.history_directory_query import workspace_counts
from amplifier_web.workspace_navigation import _index, snapshot
from test_chat_navigation import chat
from test_shell_modules import service


def test_local_filter_override_validation():
    view_patch({'workHomeFilters': None})
    view_patch({'workHomeFilters': {'navAge': '30d', 'navShowAgentCreated': True, 'navHidePinned': False}})
    view_patch({'navWorkspaceFilters': None})
    view_patch({'navWorkspaceFilters': {'navAge': 'all', 'navShowAgentCreated': True}})
    view_patch({'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {},
                                       'filters': {'navAge': '14d', 'navShowAgentCreated': True, 'navHidePinned': False}}})
    view_patch({'workWorkspaceChats': {'workspaceId': 'one', 'query': '', 'pages': {}, 'filters': None}})
    for bad in (
        {'workHomeFilters': []},
        {'workHomeFilters': {'navAge': 'invalid'}},
        {'workHomeFilters': {'navFilter': 'x'}},
        {'navWorkspaceFilters': {'navHidePinned': True}},
        {'navWorkspaceFilters': {'navAge': 'nope'}},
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


async def test_local_overrides_scope_independently_to_workspaces_home_and_workspace_chats(service, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(chat_navigation.time, 'time', lambda: now)
    monkeypatch.setattr(history_directory_query, 'list_clock', lambda: now)
    evidence = {'creatorSessionId': 'creator', 'requestId': 'req-1'}
    ws_path = service.state['workspaces'][0]['path']
    service.state['sessions'] = [
        chat('fresh-human', recent=now - 60, workspace='one'),
        chat('fresh-agent-err', recent=now - 120, workspace='one', status='error', collaboration=evidence),
        chat('old-human', recent=now - 30 * 86400, workspace='one'),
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
            'navAge': '7d', 'navShowAgentCreated': False, 'navHidePinned': False,
            'workSurface': 'workspaces',
        }})
        ws_inst = {'id': 'workspaces', 'package': 'builtin.workspaces', 'slot': 'navigation'}
        chat_inst = {'id': 'chats', 'package': 'builtin.chats', 'slot': 'navigation'}
        shell_client = service.shell.client('scoped-filters')

        # Baseline: All workspaces, sidebar shortcuts, and pinned workspace badge all inherit global (1 chat, 0 attention).
        explorer = service.shell.navigation(shell_client, ws_inst, navigation_resources=frozenset({'workspaceExplorer'}))['workspaceExplorer']
        shortcuts = service.shell.navigation(shell_client, ws_inst, navigation_resources=frozenset({'workspaceShortcuts'}))['workspaceShortcuts']
        pinned = service.shell.navigation(shell_client, chat_inst, navigation_resources=frozenset({'pinnedNavigation'}))['pinnedNavigation']
        row_exp = next(r for r in explorer['rows'] if r['workspaceId'] == 'one')
        row_pin = next(item['row'] for item in pinned['items'] if item['kind'] == 'workspace' and item['row']['workspaceId'] == 'one')
        assert explorer['filters'] == {'age': '7d', 'showAgentCreated': False, 'local': False}
        assert row_exp['chatCount'] == 1 and row_exp['activityCounts']['attention'] == 0
        assert row_pin['chatCount'] == 1 and row_pin['activityCounts']['attention'] == 0
        assert all(r['workspaceId'] != 'one' for r in shortcuts)  # pinned workspace stays in Pinned

        # Local override on All workspaces ONLY affects workspaceExplorer, not pinned workspace badge!
        await service.dispatch('view.update', {'patch': {
            'navWorkspaceFilters': {'navAge': 'all', 'navShowAgentCreated': True},
        }})
        explorer_local = service.shell.navigation(shell_client, ws_inst, navigation_resources=frozenset({'workspaceExplorer'}))['workspaceExplorer']
        pinned_after = service.shell.navigation(shell_client, chat_inst, navigation_resources=frozenset({'pinnedNavigation'}))['pinnedNavigation']
        row_exp_local = next(r for r in explorer_local['rows'] if r['workspaceId'] == 'one')
        row_pin_after = next(item['row'] for item in pinned_after['items'] if item['kind'] == 'workspace' and item['row']['workspaceId'] == 'one')
        assert explorer_local['filters'] == {'age': 'all', 'showAgentCreated': True, 'local': True}
        assert row_exp_local['chatCount'] == 3 and row_exp_local['activityCounts']['attention'] == 1
        assert row_pin_after['chatCount'] == 1 and row_pin_after['activityCounts']['attention'] == 0

        # Clearing navWorkspaceFilters returns All workspaces to global.
        await service.dispatch('view.update', {'patch': {'navWorkspaceFilters': None}})
        explorer_reset = service.shell.navigation(shell_client, ws_inst, navigation_resources=frozenset({'workspaceExplorer'}))['workspaceExplorer']
        assert explorer_reset['filters'] == {'age': '7d', 'showAgentCreated': False, 'local': False}
        assert next(r for r in explorer_reset['rows'] if r['workspaceId'] == 'one')['chatCount'] == 1

        # Home local override affects Home workHome only, not global or Workspace chats.
        await service.dispatch('view.update', {'patch': {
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
