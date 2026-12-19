"""Focused regressions for explicit session.create(agentCreated), scratch exclusion, and ghost workspace pruning."""
from __future__ import annotations

import json
import os
import sqlite3
import uuid
import pytest

from amplifier_web import chat_navigation
from amplifier_web.native_history import NativeHistory
from amplifier_web.service import AppService
from amplifier_web.session_files import is_session_scratch_project, project_slug
from amplifier_web.session_navigation import is_agent_created
from amplifier_web.session_projection import persist as project_persist


class _IdleRuntime:
    async def start(self, *args, **kwargs):
        return None

    async def control(self, *args, **kwargs):
        return {}

    async def close(self):
        return None


def _write_native_session(home, workspace, session_id, *, title='Native chat'):
    directory = home / 'projects' / project_slug(workspace) / 'sessions' / session_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'metadata.json').write_text(json.dumps({
        'session_id': session_id,
        'working_dir': str(workspace),
        'bundle': 'anchors',
        'name': title,
    }))
    (directory / 'transcript.jsonl').write_text(json.dumps({'role': 'user', 'content': 'hello'}) + '\n')
    return directory


@pytest.mark.asyncio
async def test_session_create_agent_created_flag_and_restart_persistence(tmp_path):
    data_dir = tmp_path / 'app'
    workspace = tmp_path / 'ws'
    workspace.mkdir()

    service = AppService(data_dir, _IdleRuntime(), workspace=workspace)
    try:
        human = await service.dispatch('session.create', {
            'workspace': str(workspace),
            'title': 'Human chat',
            'select': True,
        })
        human_id = human['sessionId']

        relay = await service.dispatch('session.create', {
            'workspace': str(workspace),
            'title': '[Relay] Automated fix',
            'select': False,
            'agentCreated': True,
        })
        relay_id = relay['sessionId']

        internal = await service.dispatch('session.create', {
            'workspace': str(workspace),
            'purpose': 'terminal-tool',
            'agentCreated': True,
            'select': False,
        })
        internal_id = internal['sessionId']

        relay_row = service._session(relay_id)
        assert relay_row.get('agentCreated') is True
        assert is_agent_created(relay_row) is True
        assert is_agent_created(service._session(human_id)) is False
        assert service._session(internal_id).get('agentCreated') is not True
        assert is_agent_created(service._session(internal_id)) is False

        flags = dict(service.db.execute(
            'SELECT id, agent_created FROM history_local_rows WHERE id IN (?, ?)',
            (human_id, relay_id),
        ).fetchall())
        assert flags == {human_id: 0, relay_id: 1}

        service.state['view']['navChatScope'] = 'all'
        service.state['view']['navShowAgentCreated'] = False
        assert [row['id'] for row in chat_navigation.snapshot(service.state, section='recent')['items']] == [human_id]

        service.state['view']['navShowAgentCreated'] = True
        assert {row['id'] for row in chat_navigation.snapshot(service.state, section='recent')['items']} == {human_id, relay_id}
    finally:
        await service.close()

    reopened = AppService(data_dir, _IdleRuntime(), workspace=workspace)
    try:
        reloaded = reopened._session(relay_id)
        assert reloaded.get('agentCreated') is True
        assert is_agent_created(reloaded) is True
        assert reopened.db.execute(
            'SELECT agent_created FROM history_local_rows WHERE id=?', (relay_id,)
        ).fetchone()[0] == 1
        reopened.state['view']['navChatScope'] = 'all'
        reopened.state['view']['navShowAgentCreated'] = False
        visible_ids = [row['id'] for row in chat_navigation.snapshot(reopened.state, section='recent')['items']]
        assert relay_id not in visible_ids and human_id in visible_ids
    finally:
        await reopened.close()


def test_agent_created_false_does_not_override_provenance_and_projection_retains_true(tmp_path):
    assert is_agent_created({
        'id': 'c1', 'sessionKind': 'root', 'agentCreated': False,
        'collaboration': {'creatorSessionId': 'src', 'requestId': 'req'},
    }) is True
    assert is_agent_created({
        'id': 'h1', 'sessionKind': 'root', 'agentCreated': False,
        'handoffProvenance': {
            'sessionId': 'src', 'requestId': 'req', 'createCommandId': 'cmd',
            'mode': 'full', 'origin': 'agent', 'intent': 'autonomous',
        },
    }) is True

    workspace = tmp_path / 'ws'
    workspace.mkdir()
    projected = project_persist(
        tmp_path / 'app',
        {
            'sessions': [{
                'id': 'native-flagged',
                'title': 'Native flagged',
                'titleSource': 'native',
                'workspace': str(workspace),
                'workspaceId': 'ws-1',
                'nativeProject': project_slug(workspace),
                'nativeIdentity': 'native-flagged',
                'nativeRevision': [100, 10],
                '_catalogRecentAt': 100.0,
                'recentActivityAt': 100.0,
                'sessionKind': 'root',
                'historyManaged': True,
                'agentCreated': True,
            }],
        },
        {},
    )
    assert any(row['id'] == 'native-flagged' and row.get('agentCreated') is True for row in projected['sessions'])


def test_native_history_excludes_session_scratch_and_retires_cached_entries(tmp_path):
    home = tmp_path / 'amplifier-home'
    app_dir = tmp_path / 'app-data'
    cache_path = app_dir / 'native-catalog.sqlite3'
    app_dir.mkdir(parents=True)

    session_uuid = str(uuid.uuid4())
    scratch_ws = app_dir / 'sessions' / session_uuid / 'scratch' / 'tmpabc123'
    scratch_ws.mkdir(parents=True)
    real_ws = tmp_path / 'real-workspace'
    real_ws.mkdir()
    similar_ws = app_dir / 'sessions' / 'not-a-uuid' / 'scratch'
    similar_ws.mkdir(parents=True)
    sibling_hyphen_ws = app_dir / 'sessions' / session_uuid / 'scratch-foo'
    sibling_hyphen_ws.mkdir(parents=True)
    upper_ws = app_dir / 'sessions' / session_uuid / 'SCRATCH' / 'bar'
    if os.name != 'nt':
        upper_ws.mkdir(parents=True)

    scratch_slug = project_slug(scratch_ws)
    real_slug = project_slug(real_ws)
    similar_slug = project_slug(similar_ws)
    sibling_hyphen_slug = project_slug(sibling_hyphen_ws)

    assert is_session_scratch_project(scratch_slug, app_dir, str(scratch_ws)) is True
    assert is_session_scratch_project(scratch_slug, app_dir, None) is True
    assert is_session_scratch_project(real_slug, app_dir, str(real_ws)) is False
    assert is_session_scratch_project(similar_slug, app_dir, str(similar_ws)) is False
    assert is_session_scratch_project(sibling_hyphen_slug, app_dir, str(sibling_hyphen_ws)) is False
    if os.name != 'nt':
        upper_slug = project_slug(upper_ws)
        assert is_session_scratch_project(upper_slug, app_dir, str(upper_ws)) is False
        assert is_session_scratch_project(upper_slug, app_dir, None) is False

    scratch_dir = _write_native_session(home, scratch_ws, str(uuid.uuid4()), title='Leaked Probe')
    _write_native_session(home, real_ws, str(uuid.uuid4()), title='Real Chat')
    _write_native_session(home, similar_ws, str(uuid.uuid4()), title='Similar Name Chat')
    _write_native_session(home, sibling_hyphen_ws, str(uuid.uuid4()), title='Sibling Hyphen Chat')
    if os.name != 'nt':
        _write_native_session(home, upper_ws, str(uuid.uuid4()), title='Uppercase Scratch Chat')

    fresh = NativeHistory(home, app_data_dir=app_dir)
    found_projects = {w['nativeProject'] for w in fresh.scan()['workspaces']}
    assert scratch_slug not in found_projects
    expected_present = {real_slug, similar_slug, sibling_hyphen_slug}
    if os.name != 'nt':
        expected_present.add(upper_slug)
    assert expected_present <= found_projects
    fresh.close()

    pre = NativeHistory(home, cache_path=cache_path, directory=True)
    for _ in range(10):
        _, delta = pre.scan_changes(force=True)
        if delta['reconciliation']['phase'] == 'complete':
            break
    assert scratch_slug in pre._projects
    pre.close()

    post = NativeHistory(home, cache_path=cache_path, directory=True, app_data_dir=app_dir)
    try:
        for _ in range(20):
            _, delta = post.scan_changes(force=True)
            if delta['reconciliation']['phase'] == 'complete':
                break
        assert delta['reconciliation']['phase'] == 'complete'
        assert scratch_slug not in post._projects
        assert expected_present <= set(post._projects)
        assert scratch_dir.exists()

        # Incremental/watched arrival of a new scratch project must not admit it either.
        new_scratch_ws = app_dir / 'sessions' / str(uuid.uuid4()) / 'scratch' / 'tmpwatch1'
        new_scratch_ws.mkdir(parents=True)
        new_scratch_slug = project_slug(new_scratch_ws)
        new_sid = str(uuid.uuid4())
        _write_native_session(home, new_scratch_ws, new_sid, title='Watched Scratch')
        post._pending_invalidations.add((new_scratch_slug, new_sid, 'metadata'))
        for _ in range(10):
            _, inc_delta = post.scan_changes(force=False)
            if not post._recovery_urgent and not post._pending_invalidations and post._recovery is None:
                break
        assert new_scratch_slug not in post._projects
    finally:
        post.close()

    with sqlite3.connect(cache_path) as db:
        assert db.execute('SELECT count(*) FROM native_projects WHERE project=?', (scratch_slug,)).fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM native_rows WHERE project=?', (scratch_slug,)).fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM native_projects WHERE project=?', (new_scratch_slug,)).fetchone()[0] == 0


def _ghost_rows(scratch_ws, scratch_slug):
    return [
        {'id': 'ghost-unavail', 'name': '-tmp-old-pytest', 'path': None, 'available': False,
         'nativeProject': '-tmp-old-pytest', 'sessionCount': 3, 'workerSessionCount': 0, 'internalSessionCount': 0},
        {'id': 'ghost-scratch', 'name': 'tmp999', 'path': str(scratch_ws), 'available': True,
         'nativeProject': scratch_slug, 'sessionCount': 1, 'workerSessionCount': 0, 'internalSessionCount': 0},
        {'id': 'transient-ws', 'name': '-tmp-transient', 'path': None, 'available': False,
         'nativeProject': '-tmp-transient', 'retention': 'transient', 'sessionCount': 0},
        {'id': 'renamed-ws', 'name': 'My Old Project', 'path': None, 'available': False,
         'nativeProject': '-old-custom-project', 'sessionCount': 0},
        {'id': 'pinned-ws', 'name': '-pinned-old', 'path': None, 'available': False,
         'nativeProject': '-pinned-old', 'sessionCount': 0},
        {'id': 'canvas-ref-ws', 'name': '-canvas-old', 'path': None, 'available': False,
         'nativeProject': '-canvas-old', 'sessionCount': 0},
        {'id': 'archived-ws', 'name': '-archived-old', 'path': None, 'available': False,
         'archived': True, 'nativeProject': '-archived-old', 'sessionCount': 0},
    ]


@pytest.mark.asyncio
async def test_stale_ghost_workspace_pruning_honors_phase_and_protection_guards(tmp_path):
    data_dir = tmp_path / 'app'
    home = tmp_path / 'amplifier-home'
    real_ws = tmp_path / 'real'
    real_ws.mkdir()
    offline_drive = tmp_path / 'unmounted-drive'
    offline_drive.mkdir()
    offline_slug = project_slug(offline_drive)
    _write_native_session(home, offline_drive, str(uuid.uuid4()), title='Offline drive chat')
    offline_drive.rmdir()

    scratch_ws = data_dir / 'sessions' / str(uuid.uuid4()) / 'scratch' / 'tmp999'
    scratch_ws.mkdir(parents=True)
    scratch_slug = project_slug(scratch_ws)

    service = AppService(data_dir, _IdleRuntime(), workspace=real_ws)
    try:
        service.history.index.close()
        service.history.index = NativeHistory(
            home, watch=False, directory=True,
            cache_path=data_dir / 'native-catalog.sqlite3', app_data_dir=data_dir,
        )
        service.state['workspaces'].extend(_ghost_rows(scratch_ws, scratch_slug))
        service.state['pinnedWorkspaceIds'] = ['pinned-ws']
        service.state['canvasArtifacts'] = [{'id': 'art-1', 'workspaceId': 'canvas-ref-ws'}]

        # Incomplete or unavailable recovery phases must prune nothing.
        for bad_phase in ('running', 'not-started', 'unavailable'):
            orig = service.history.index.scan_changes
            service.history.index.scan_changes = lambda **kw: (
                f'tok-{bad_phase}',
                {'reset': True, 'sessions': [], 'workspaces': [], 'removed': [], 'removedProjects': [], 'issues': [],
                 'projectCount': 0, 'sessionCount': 0, 'workerSessionCount': 0, 'internalSessionCount': 0,
                 'reconciliation': {'phase': bad_phase, 'completedAt': None}, 'directoryReady': True},
            )
            try:
                await service.history.refresh_catalog(force=True)
                ids_now = {w['id'] for w in service.state['workspaces']}
                assert {'ghost-unavail', 'ghost-scratch'} <= ids_now
            finally:
                service.history.index.scan_changes = orig

        # Complete recovery prunes only unreferenced discovery-only ghosts without hiding them.
        for _ in range(20):
            await service.history.refresh_catalog(force=True)
            if service.state['sharedHistory'].get('reconciliation', {}).get('phase') == 'complete':
                break
        assert service.state['sharedHistory']['reconciliation']['phase'] == 'complete'

        surviving = {w['id']: w for w in service.state['workspaces']}
        assert 'ghost-unavail' not in surviving and 'ghost-scratch' not in surviving
        assert 'ghost-unavail' not in service.state.get('hiddenNativeWorkspaces', [])
        assert 'ghost-scratch' not in service.state.get('hiddenNativeWorkspaces', [])
        assert {'transient-ws', 'renamed-ws', 'pinned-ws', 'canvas-ref-ws', 'archived-ws'} <= set(surviving)
        assert any(w.get('nativeProject') == offline_slug for w in surviving.values())
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_workspace_add_stamps_created_at_on_existing_auto_row_while_rename_does_not(tmp_path):
    data_dir = tmp_path / 'app'
    real_ws = tmp_path / 'real'
    real_ws.mkdir()
    auto_dir = tmp_path / 'auto-discovered'
    auto_dir.mkdir()
    auto_id = uuid.uuid5(uuid.NAMESPACE_URL, str(auto_dir.resolve())).hex

    service = AppService(data_dir, _IdleRuntime(), workspace=real_ws)
    try:
        service.state['workspaces'].append({
            'id': auto_id,
            'name': 'auto-discovered',
            'path': str(auto_dir.resolve()),
            'available': True,
            'nativeProject': project_slug(auto_dir),
            'sessionCount': 0,
        })
        await service.dispatch('workspace.rename', {'id': auto_id, 'name': 'Renamed Auto'})
        renamed_row = next(w for w in service.state['workspaces'] if w['id'] == auto_id)
        assert 'createdAt' not in renamed_row

        await service.dispatch('workspace.add', {'path': str(auto_dir)})
        added_row = next(w for w in service.state['workspaces'] if w['id'] == auto_id)
        assert isinstance(added_row.get('createdAt'), (int, float))
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_pruner_preserves_references_last_workspace_and_skips_routine_deltas(tmp_path):
    data_dir = tmp_path / 'app'
    real_ws = tmp_path / 'real'
    real_ws.mkdir()
    avail_non_scratch = tmp_path / 'avail-auto'
    avail_non_scratch.mkdir()

    service = AppService(data_dir, _IdleRuntime(), workspace=real_ws)
    try:
        # Local history row protects its workspace even if unavailable & absent from catalog.
        local_chat = await service.dispatch('session.create', {'workspace': str(real_ws), 'title': 'Local'})
        local_ws_id = 'local-row-ws'
        service.db.execute(
            'UPDATE history_local_rows SET workspace_id=?, native_project=? WHERE id=?',
            (local_ws_id, '-local-row-proj', local_chat['sessionId']),
        )
        service.db.commit()

        service.state['workspaces'].extend([
            {'id': local_ws_id, 'name': '-local-row-proj', 'path': None, 'available': False,
             'nativeProject': '-local-row-proj', 'sessionCount': 0},
            {'id': 'avail-auto-ws', 'name': 'avail-auto', 'path': str(avail_non_scratch), 'available': True,
             'nativeProject': project_slug(avail_non_scratch), 'sessionCount': 0},
            {'id': 'explicit-created-ws', 'name': '-explicit-old', 'path': None, 'available': False,
             'nativeProject': '-explicit-old', 'createdAt': 100.0, 'sessionCount': 0},
        ])
        by_id = {w['id']: w for w in service.state['workspaces']}
        assert service.history._prune_stale_native_workspaces(service.state, by_id, set(), set()) is False
        assert {local_ws_id, 'avail-auto-ws', 'explicit-created-ws'} <= {w['id'] for w in service.state['workspaces']}

        # Final remaining workspace is never pruned even if otherwise eligible.
        only_ghost = {'id': 'only-ghost', 'name': '-only-ghost', 'path': None, 'available': False,
                      'nativeProject': '-only-ghost', 'sessionCount': 0}
        minimal_state = {'workspaces': [only_ghost], 'sessions': [], 'pinnedWorkspaceIds': []}
        assert service.history._prune_stale_native_workspaces(minimal_state, {'only-ghost': only_ghost}, set(), set()) is False
        assert len(minimal_state['workspaces']) == 1

        # Routine non-full delta when phase is already complete must not invoke pruning.
        service.state['sharedHistory']['reconciliation'] = {'phase': 'complete', 'completedAt': 1.0}
        service.history._local_revision = service._history_local_revision
        calls = []
        service.history._prune_stale_native_workspaces = lambda *a, **kw: calls.append(1) or False
        orig_scan = service.history.index.scan_changes
        service.history.index.scan_changes = lambda **kw: (
            'tok-delta',
            {'reset': False, 'sessions': [], 'workspaces': [], 'removed': [], 'removedProjects': [], 'issues': [],
             'projectCount': 0, 'sessionCount': 0, 'workerSessionCount': 0, 'internalSessionCount': 0,
             'reconciliation': {'phase': 'complete', 'completedAt': 1.0}, 'directoryReady': True},
        )
        try:
            await service.history.refresh_catalog(force=False)
            assert calls == []
        finally:
            service.history.index.scan_changes = orig_scan
    finally:
        await service.close()
