"""End-to-end tests for decoupled conversation.id != executionSessionId on native chats (PR 3C)."""
from pathlib import Path
import uuid

import pytest

from amplifier_web import managed_deletion
from amplifier_web.conversation_participants import (
    NATIVE_PARTICIPANT_KIND,
    execution_session_id,
    has_decoupled_execution_id,
    native_execution_id,
)
from amplifier_web.errors import AppError
from amplifier_web.host.storage import SessionStore
from amplifier_web.management import Management
from amplifier_web.service import AppService
from amplifier_web.session_files import amplifier_home, project_slug
from amplifier_web.session_health import inspect_session
from amplifier_web.session_projection import view_path
from test_service import Runtime


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    data_dir = tmp_path / 'unified-home'
    amp_home = tmp_path / 'amplifier-home'
    ws = tmp_path / 'workspace'
    data_dir.mkdir()
    amp_home.mkdir()
    ws.mkdir()
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(data_dir))
    monkeypatch.setenv('AMPLIFIER_HOME', str(amp_home))
    return data_dir, amp_home, ws


async def test_decoupled_workspace_chat_create_rename_restart_fork_export_and_delete(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    assert conv_id != exec_id

    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        # 1. Create decoupled native workspace conversation.
        created = await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled Chat'},
            command_id='create-decoupled-1',
        )
        assert created['accepted'] is True
        assert created['result']['sessionId'] == conv_id
        session = app._session(conv_id)
        assert session['id'] == conv_id
        assert session['runtimeSessionId'] == exec_id
        assert native_execution_id(session) == exec_id
        assert execution_session_id(session) == exec_id
        assert has_decoupled_execution_id(session) is True

        # Idempotent replay of the same command_id succeeds instead of hitting collision check.
        replay = await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled Chat'},
            command_id='create-decoupled-1',
        )
        assert replay['duplicate'] is True
        assert replay['result']['sessionId'] == conv_id

        # All public projections and inspect_session expose decoupled executionSessionId.
        b_row = next(row for row in app.browser_state()['sessions'] if row['id'] == conv_id)
        s_row = app.session_state(conv_id)['sessions'][0]
        assert b_row['participants'][0]['kind'] == NATIVE_PARTICIPANT_KIND
        assert b_row['participants'][0]['executionSessionId'] == exec_id
        assert s_row['participants'] == b_row['participants']
        report = inspect_session(data_dir, session)
        assert report['sessionId'] == conv_id
        assert report['runtimeSessionId'] == exec_id
        assert report['participants'][0]['executionSessionId'] == exec_id

        # 2. Seed a real Foundation transcript under exec_id, then rename and verify metadata.json
        # is updated under exec_dir (never creating conv_dir).
        store = SessionStore.for_app(data_dir, str(ws))
        exec_dir = store.directory(exec_id)
        conv_dir = store.directory(conv_id)
        store.save(exec_id, [
            {'role': 'user', 'content': 'Decoupled hello'},
            {'role': 'assistant', 'content': 'Decoupled reply'},
        ], {'working_dir': str(ws), 'bundle': session['bundle']})
        session['messages'] = [
            {'id': 'm1', 'role': 'user', 'text': 'Decoupled hello', 'via': 'chat', 'createdAt': 1.0},
            {'id': 'm2', 'role': 'assistant', 'text': 'Decoupled reply', 'via': 'chat', 'createdAt': 2.0},
        ]
        await app.dispatch('session.rename', {'id': conv_id, 'title': 'Renamed Decoupled'})
        assert (exec_dir / 'metadata.json').is_file()
        assert 'Renamed Decoupled' in (exec_dir / 'metadata.json').read_text(encoding='utf-8')
        assert not (conv_dir / 'metadata.json').exists()
        assert view_path(data_dir, session) == exec_dir / 'unified' / 'view.json'

        # 3. Export (Markdown preview) preserves conversation ID and readable history.
        exported = await app.dispatch(
            'session.export',
            {'id': conv_id, 'format': 'markdown', 'destination': 'none'},
        )
        assert exported['accepted'] is True
        assert exported['result']['sessionId'] == conv_id

        # 4. Fork reads Foundation transcript from exec_id and preserves parentId == conv_id.
        forked = await app.dispatch('session.fork', {'id': conv_id})
        fork_id = forked['state']['selectedSessionId']
        assert fork_id != conv_id
        fork_row = app._session(fork_id)
        assert fork_row['parentId'] == conv_id
        assert [m['text'] for m in fork_row['messages']] == ['Decoupled hello', 'Decoupled reply']

        # 5. Sibling workspace chat stays untouched when deleting the decoupled chat.
        sibling = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Sibling Chat'})
        sib_id = sibling['result']['sessionId']
        await app.close()

        # 6. Restart preserves conv_id, exec_id, renamed title, and messages.
        reopened = AppService(data_dir, Runtime(), workspace=str(ws))
        try:
            restored = reopened._session(conv_id)
            assert restored['id'] == conv_id
            assert restored['runtimeSessionId'] == exec_id
            assert restored['title'] == 'Renamed Decoupled'
            assert [m['text'] for m in restored['messages']] == ['Decoupled hello', 'Decoupled reply']

            # 7. Permanent deletion of the decoupled workspace chat removes exec_dir without touching sibling or ws.
            deleted = await reopened.dispatch('session.delete', {'id': conv_id})
            assert deleted['result']['deleted'] is True
            await managed_deletion.wait_pending_purges(reopened)
            assert not exec_dir.exists()
            assert ws.is_dir()
            assert reopened._session(sib_id)['title'] == 'Sibling Chat'
        finally:
            await reopened.close()
    finally:
        if not app.closed:
            await app.close()


async def test_decoupled_managed_chat_create_and_delete_cleans_both_roots(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())

    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        created = await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'location': {'kind': 'managed'}, 'title': 'Decoupled Managed'},
            command_id='create-managed-decoupled',
        )
        assert created['accepted'] is True
        assert created['result']['sessionId'] == conv_id
        session = app._session(conv_id)
        assert session['runtimeSessionId'] == exec_id
        managed_folder = Path(session['workspace'])
        assert managed_folder == data_dir.resolve() / 'chats' / conv_id / 'files'

        # Seed Foundation session + descendant worker under exec_id in the managed chat project.
        store = SessionStore.for_app(data_dir, str(managed_folder))
        exec_dir = store.directory(exec_id)
        worker_id = f'{exec_id}-child_explorer'
        worker_dir = store.directory(worker_id)
        store.save(exec_id, [{'role': 'user', 'content': 'hi'}], {'working_dir': str(managed_folder), 'bundle': session['bundle']})
        store.save(worker_id, [{'role': 'user', 'content': 'child'}], {
            'working_dir': str(managed_folder),
            'parent_id': exec_id,
            'bundle': session['bundle'],
        })
        assert exec_dir.is_dir() and worker_dir.is_dir()

        # Deleting the decoupled managed chat verifies ownership and removes chats/<conv_id>, exec_dir, and worker_dir.
        deleted = await app.dispatch('session.delete', {'id': conv_id})
        assert deleted['result']['deleted'] is True
        await managed_deletion.wait_pending_purges(app)
        assert not managed_folder.parent.exists()
        assert not exec_dir.exists()
        assert not worker_dir.exists()
    finally:
        await app.close()


async def test_execution_session_id_validation_and_collision_guards(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        # 1. Invalid / path-traversal IDs are rejected before creating any managed folder.
        chats_dir = data_dir / 'chats'
        for bad_id in ('../escape', 'bad/slash', '   '):
            with pytest.raises(AppError) as exc_info:
                await app.dispatch(
                    'session.create',
                    {'location': {'kind': 'managed'}, 'executionSessionId': bad_id},
                )
            assert exc_info.value.status in {400, 409}
        assert not chats_dir.exists() or list(chats_dir.iterdir()) == []

        # 2. Managed chats reject executionSessionId values outside Foundation's shared_identity grammar.
        with pytest.raises(AppError, match='valid execution session ID'):
            await app.dispatch(
                'session.create',
                {'location': {'kind': 'managed'}, 'executionSessionId': 'has_underscore_bad'},
            )
        assert not chats_dir.exists() or list(chats_dir.iterdir()) == []

        # 3. External chats refuse explicit executionSessionId.
        with pytest.raises(AppError, match='remote execution session'):
            await app.dispatch(
                'session.create',
                {'workspace': str(ws), 'externalAgentId': 'soren', 'executionSessionId': str(uuid.uuid4())},
            )

        # 4. Colliding with an existing session's id or executionSessionId is refused.
        exec_used = str(uuid.uuid4())
        first = await app.dispatch(
            'session.create',
            {'workspace': str(ws), 'executionSessionId': exec_used, 'title': 'First'},
        )
        first_id = first['result']['sessionId']
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': exec_used})
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': first_id})

        # 5. Pre-existing on-disk Foundation transcript cannot be hijacked by session.create.
        existing_cli_id = str(uuid.uuid4())
        store = SessionStore.for_app(data_dir, str(ws))
        store.save(existing_cli_id, [{'role': 'user', 'content': 'existing cli'}], {'working_dir': str(ws)})
        with pytest.raises(AppError, match='native transcript already exists'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': existing_cli_id})
    finally:
        await app.close()


async def test_history_shared_open_reuses_existing_decoupled_conversation(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())

    class SharedProbeRuntime(Runtime):
        async def shared_state_probe(self, request):
            return {
                'id': request['sessionId'],
                'workspace': str(ws.resolve()),
                'bundle': 'work',
                'name': 'Shared CLI title',
                'offset': 0,
                'totalMessages': 1,
                'messages': [{'role': 'user', 'text': 'From CLI'}],
            }

    app = AppService(data_dir, SharedProbeRuntime(), workspace=str(ws))
    app.management = Management(app)
    try:
        await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled'},
        )
        before_count = len(app.state['sessions'])
        await app.management.command('history.shared.open', {'id': exec_id, 'workspace': str(ws)})
        assert len(app.state['sessions']) == before_count
        assert app.state['selectedSessionId'] == conv_id
        assert app._session(conv_id)['messages'][0]['text'] == 'From CLI'
    finally:
        await app.close()


async def test_history_directory_deduplicates_decoupled_chat_against_native_catalog(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())

    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled Native'},
        )
        store = SessionStore.for_app(data_dir, str(ws))
        store.save(exec_id, [{'role': 'user', 'content': 'hi'}], {'working_dir': str(ws), 'name': 'Native Name'})
        # Syncing the native catalog row for exec_id must resolve to conv_id, never duplicate it.
        proj = project_slug(str(ws))
        assert app.directory.resolve(exec_id)['id'] == conv_id
        assert app.directory.resolve(conv_id)['id'] == conv_id
        rows = app.directory.select("native_project=? AND native_id=?", (proj, exec_id), limit=10)
        assert [row['id'] for row in rows] == [conv_id]
    finally:
        await app.close()


def test_default_session_create_remains_unchanged_without_execution_session_id(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        row = app._new_session({'workspace': str(ws), 'title': 'Legacy'}, new_root=True)
        assert 'runtimeSessionId' not in row
        assert native_execution_id(row) == row['id']
        assert has_decoupled_execution_id(row) is False
    finally:
        import asyncio
        asyncio.run(app.close())
