"""End-to-end tests for decoupled conversation.id != executionSessionId on native chats (PR 3C)."""
import asyncio
import json
from pathlib import Path
import uuid

import pytest

from amplifier_web import cold_display, managed_deletion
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
from amplifier_web.session_files import project_slug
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
        created = await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled Chat'},
            command_id='create-decoupled-1',
        )
        assert created['accepted'] is True and created['result']['sessionId'] == conv_id
        session = app._session(conv_id)
        assert session['id'] == conv_id and session['runtimeSessionId'] == exec_id
        assert native_execution_id(session) == exec_id
        assert execution_session_id(session) == exec_id
        assert has_decoupled_execution_id(session) is True

        # Idempotent replay succeeds instead of failing its own collision check.
        replay = await app.dispatch(
            'session.create',
            {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled Chat'},
            command_id='create-decoupled-1',
        )
        assert replay['duplicate'] is True and replay['result']['sessionId'] == conv_id

        # Public projections and inspect_session expose decoupled executionSessionId.
        b_row = next(row for row in app.browser_state()['sessions'] if row['id'] == conv_id)
        s_row = app.session_state(conv_id)['sessions'][0]
        assert b_row['participants'][0]['kind'] == NATIVE_PARTICIPANT_KIND
        assert b_row['participants'][0]['executionSessionId'] == exec_id
        assert s_row['participants'] == b_row['participants']
        report = inspect_session(data_dir, session)
        assert report['sessionId'] == conv_id and report['runtimeSessionId'] == exec_id

        # Seed Foundation transcript under exec_id, rename, and verify metadata.json lives under exec_dir.
        store = SessionStore.for_app(data_dir, str(ws))
        exec_dir, conv_dir = store.directory(exec_id), store.directory(conv_id)
        store.save(exec_id, [
            {'role': 'user', 'content': 'Transcript-only exec hello'},
            {'role': 'assistant', 'content': 'Transcript-only exec reply'},
        ], {'working_dir': str(ws), 'bundle': session['bundle']})
        session['messages'] = [
            {'id': 'm1', 'role': 'user', 'text': 'Decoupled hello', 'via': 'chat', 'createdAt': 1.0},
            {'id': 'm2', 'role': 'assistant', 'text': 'Decoupled reply', 'via': 'chat', 'createdAt': 2.0},
        ]
        await app.dispatch('session.rename', {'id': conv_id, 'title': 'Renamed Decoupled'})
        assert 'Renamed Decoupled' in (exec_dir / 'metadata.json').read_text(encoding='utf-8')
        assert not (conv_dir / 'metadata.json').exists()
        assert view_path(data_dir, session) == exec_dir / 'unified' / 'view.json'

        # Markdown export includes the conversation's readable content.
        exported = await app.dispatch('session.export', {'id': conv_id, 'format': 'markdown', 'destination': 'none'})
        assert exported['result']['sessionId'] == conv_id
        md_text = cold_display.load(app.db, exported['result']['content'])
        assert 'Decoupled hello' in md_text and 'Decoupled reply' in md_text

        # Fork reads Foundation transcript from exec_id (not conv_id) and preserves parentId == conv_id.
        forked = await app.dispatch('session.fork', {'id': conv_id})
        fork_id = forked['state']['selectedSessionId']
        fork_row = app._session(fork_id)
        assert fork_id != conv_id and fork_row['parentId'] == conv_id
        fork_saved = store.load(fork_id)
        assert fork_saved is not None and fork_saved[0][0]['content'] == 'Transcript-only exec hello'

        sibling = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Sibling Chat'})
        sib_id = sibling['result']['sessionId']
        await app.close()

        # Restart preserves conv_id, exec_id, renamed title, and deletes cleanly without touching sibling/ws.
        reopened = AppService(data_dir, Runtime(), workspace=str(ws))
        try:
            restored = reopened._session(conv_id)
            assert restored['id'] == conv_id and restored['runtimeSessionId'] == exec_id
            assert restored['title'] == 'Renamed Decoupled'
            deleted = await reopened.dispatch('session.delete', {'id': conv_id})
            assert deleted['result']['deleted'] is True
            await managed_deletion.wait_pending_purges(reopened)
            assert not exec_dir.exists() and ws.is_dir()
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
        assert created['accepted'] is True and created['result']['sessionId'] == conv_id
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
            'working_dir': str(managed_folder), 'parent_id': exec_id, 'bundle': session['bundle'],
        })
        assert exec_dir.is_dir() and worker_dir.is_dir()

        deleted = await app.dispatch('session.delete', {'id': conv_id})
        assert deleted['result']['deleted'] is True
        await managed_deletion.wait_pending_purges(app)
        assert not managed_folder.parent.exists()
        assert not exec_dir.exists() and not worker_dir.exists()
    finally:
        await app.close()


async def test_execution_session_id_validation_and_fresh_identity_collisions(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    other_ws = tmp_path / 'other-workspace'
    other_ws.mkdir()
    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        # 1. Non-canonical UUIDs are rejected for BOTH managed and workspace chats before folder creation.
        chats_dir = data_dir / 'chats'
        nonexistent_ws = tmp_path / 'never-created-ws'
        for bad_id in ('../escape', 'bad/slash', '   ', 'has_underscore_bad', 'dots.in.id', 'AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE'):
            with pytest.raises(AppError) as exc_m:
                await app.dispatch('session.create', {'location': {'kind': 'managed'}, 'executionSessionId': bad_id})
            assert exc_m.value.status in {400, 409}
            with pytest.raises(AppError) as exc_w:
                await app.dispatch('session.create', {'workspace': str(nonexistent_ws), 'executionSessionId': bad_id})
            assert exc_w.value.status in {400, 409}
        assert not chats_dir.exists() or list(chats_dir.iterdir()) == []
        assert not nonexistent_ws.exists()

        # 2. Under-lock default-workspace path (omitted workspace) also enforces validation.
        with pytest.raises(AppError, match='canonical UUID'):
            await app.dispatch('session.create', {'executionSessionId': 'not-a-uuid'})

        # 3. External chats refuse explicit executionSessionId.
        with pytest.raises(AppError, match='remote execution session'):
            await app.dispatch(
                'session.create',
                {'workspace': str(ws), 'externalAgentId': 'soren', 'executionSessionId': str(uuid.uuid4())},
            )

        # 4. Resident & dormant collisions (both id and executionSessionId) are refused.
        exec_used = str(uuid.uuid4())
        first = await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': exec_used, 'title': 'First'})
        first_id = first['result']['sessionId']
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': exec_used})
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': first_id})

        # 5. Existing data_dir/sessions/<exec_id>/ control folder is refused.
        ctrl_id = str(uuid.uuid4())
        ctrl_dir = data_dir / 'sessions' / ctrl_id
        ctrl_dir.mkdir(parents=True)
        (ctrl_dir / 'control-state.json').write_text('{}', encoding='utf-8')
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': ctrl_id})

        # 6. Metadata-only native session folder without transcript.jsonl is refused and untouched.
        meta_only_id = str(uuid.uuid4())
        meta_dir = SessionStore.for_app(data_dir, str(ws)).directory(meta_only_id)
        meta_dir.mkdir(parents=True)
        meta_before = json.dumps({'name': 'CLI owned session', 'name_revision': 3})
        (meta_dir / 'metadata.json').write_text(meta_before, encoding='utf-8')
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': meta_only_id, 'title': 'Hijack'})
        assert (meta_dir / 'metadata.json').read_text(encoding='utf-8') == meta_before

        # 7. Native session folder in ANOTHER project is refused.
        other_proj_id = str(uuid.uuid4())
        SessionStore.for_app(data_dir, str(other_ws)).save(other_proj_id, [{'role': 'user', 'content': 'other'}], {'working_dir': str(other_ws)})
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': other_proj_id})

        # 8. Permanently deleted execution ID (tombstone) cannot be reused.
        del_exec = str(uuid.uuid4())
        to_del = await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': del_exec, 'title': 'Delete Me'})
        await app.dispatch('session.delete', {'id': to_del['result']['sessionId']})
        await managed_deletion.wait_pending_purges(app)
        with pytest.raises(AppError, match='permanently deleted'):
            await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': del_exec})

        # 9. Dormant (non-resident after restart) decoupled chat's executionSessionId is still refused.
        await app.close()
        reopened = AppService(data_dir, Runtime(), workspace=str(ws))
        try:
            reopened.state['sessions'] = []  # force directory-only dormant lookup
            with pytest.raises(AppError, match='already in use'):
                await reopened.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': exec_used})
            # Explicit id == executionSessionId is accepted for a fresh UUID.
            same_id = str(uuid.uuid4())
            same = await reopened.dispatch('session.create', {'id': same_id, 'executionSessionId': same_id, 'workspace': str(ws)})
            assert same['result']['sessionId'] == same_id
        finally:
            await reopened.close()
    finally:
        if not app.closed:
            await app.close()


async def test_concurrent_managed_creates_with_same_execution_id_leave_no_orphan_folder(isolated_env, monkeypatch):
    data_dir, _amp_home, ws = isolated_env
    shared_exec = str(uuid.uuid4())
    app = AppService(data_dir, Runtime(), workspace=str(ws))

    from amplifier_web import managed_chats
    real_allocate = managed_chats.allocate
    entered = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow_allocate(home, identity, receipt):
        loop.call_soon_threadsafe(entered.set)
        fut = asyncio.run_coroutine_threadsafe(release.wait(), loop)
        fut.result(timeout=5)
        return real_allocate(home, identity, receipt)

    monkeypatch.setattr(managed_chats, 'allocate', slow_allocate)
    try:
        # 1. Duplicate executionSessionId: second AND third callers are rejected while first is in allocate()
        # (proves losing duplicate does NOT release winner's reservation), and unhashable payloads during
        # an active reservation return AppError 400 without leaking worktrees._creation_paths.
        first = asyncio.create_task(app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'executionSessionId': shared_exec, 'title': 'First'},
            command_id='conc-1',
        ))
        await entered.wait()
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch(
                'session.create',
                {'location': {'kind': 'managed'}, 'executionSessionId': shared_exec, 'title': 'Second'},
                command_id='conc-2',
            )
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch(
                'session.create',
                {'location': {'kind': 'managed'}, 'executionSessionId': shared_exec, 'title': 'Third'},
                command_id='conc-3',
            )
        for bad_val in (['x'], {'a': 1}):
            with pytest.raises(AppError) as bad_exc:
                await app.dispatch('session.create', {'workspace': str(ws), 'executionSessionId': bad_val})
            assert bad_exc.value.status == 400
        assert not app.worktrees._creation_paths
        release.set()
        receipt = await first
        assert receipt['accepted'] is True
        assert not app._reserved_session_ids
        assert len(list((data_dir / 'chats').iterdir())) == 1

        # 2. Cross-field race: {id: X, executionSessionId: Y} paused in allocate vs {id: Z, executionSessionId: X}.
        id_x, id_y, id_z = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        entered.clear()
        release.clear()
        first_cross = asyncio.create_task(app.dispatch(
            'session.create',
            {'id': id_x, 'executionSessionId': id_y, 'location': {'kind': 'managed'}, 'title': 'Cross A'},
            command_id='cross-1',
        ))
        await entered.wait()
        with pytest.raises(AppError, match='already in use'):
            await app.dispatch(
                'session.create',
                {'id': id_z, 'executionSessionId': id_x, 'location': {'kind': 'managed'}, 'title': 'Cross B'},
                command_id='cross-2',
            )
        release.set()
        cross_receipt = await first_cross
        assert cross_receipt['accepted'] is True and cross_receipt['result']['sessionId'] == id_x
        assert not app._reserved_session_ids
        assert len(list((data_dir / 'chats').iterdir())) == 2  # exactly one new folder for Cross A

        # 3. Failed allocate() releases the reservation so a retry with the same executionSessionId succeeds.
        retry_exec = str(uuid.uuid4())
        fail_once = {'active': True}

        def flaky_allocate(home, identity, receipt):
            if fail_once['active']:
                fail_once['active'] = False
                raise OSError('transient disk failure')
            return real_allocate(home, identity, receipt)

        monkeypatch.setattr(managed_chats, 'allocate', flaky_allocate)
        with pytest.raises(AppError, match='transient disk failure'):
            await app.dispatch(
                'session.create',
                {'location': {'kind': 'managed'}, 'executionSessionId': retry_exec, 'title': 'Retry'},
                command_id='retry-fail',
            )
        assert not app._reserved_session_ids
        retried = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'executionSessionId': retry_exec, 'title': 'Retry'},
            command_id='retry-ok',
        )
        assert retried['accepted'] is True
        assert not app._reserved_session_ids
    finally:
        release.set()
        await app.close()


async def test_history_shared_open_admits_dormant_decoupled_and_rejects_collisions(isolated_env, tmp_path):
    data_dir, _amp_home, ws = isolated_env
    other_ws = tmp_path / 'other-ws'
    other_ws.mkdir()
    conv_id = str(uuid.uuid4())
    exec_id = str(uuid.uuid4())
    probe_ws = {'path': str(ws.resolve())}

    class SharedProbeRuntime(Runtime):
        async def shared_state_probe(self, request):
            return {
                'id': request['sessionId'],
                'workspace': probe_ws['path'],
                'bundle': 'work',
                'name': 'Shared CLI title',
                'offset': 0,
                'totalMessages': 1,
                'messages': [{'role': 'user', 'text': 'From CLI'}],
            }

    app = AppService(data_dir, SharedProbeRuntime(), workspace=str(ws))
    try:
        await app.dispatch('session.create', {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws), 'title': 'Decoupled'})
        await app.close()

        # 1. Dormant decoupled chat after restart is admitted and reused — no duplicate row.
        reopened = AppService(data_dir, SharedProbeRuntime(), workspace=str(ws))
        reopened.management = Management(reopened)
        try:
            reopened.state['sessions'] = []  # ensure non-resident before history.shared.open
            await reopened.management.command('history.shared.open', {'id': exec_id, 'workspace': str(ws)})
            assert reopened.state['selectedSessionId'] == conv_id
            assert [s['id'] for s in reopened.state['sessions']] == [conv_id]
            assert reopened._session(conv_id)['messages'][0]['text'] == 'From CLI'

            # 2. Different workspace raises instead of overwriting.
            probe_ws['path'] = str(other_ws.resolve())
            with pytest.raises(ValueError, match='different workspace'):
                await reopened.management.perform('history.shared.open', {'id': exec_id, 'workspace': str(other_ws)})

            # 3. Unrelated public-ID collision (decoupled chat whose public id == requested id but exec differs).
            probe_ws['path'] = str(ws.resolve())
            with pytest.raises(ValueError, match='already in use'):
                await reopened.management.perform('history.shared.open', {'id': conv_id, 'workspace': str(ws)})

            # 4. External chat whose public id == requested id is refused without overwriting.
            ext_id = str(uuid.uuid4())
            reopened.state['sessions'].append({
                'id': ext_id, 'title': 'External', 'workspace': str(ws), 'status': 'idle',
                'messages': [{'id': 'em1', 'role': 'user', 'text': 'keep me'}],
                'externalAgent': {'id': 'soren', 'label': 'Soren'},
            })
            with pytest.raises(ValueError, match='already in use'):
                await reopened.management.perform('history.shared.open', {'id': ext_id, 'workspace': str(ws)})
            assert reopened._session(ext_id)['messages'][0]['text'] == 'keep me'
        finally:
            await reopened.close()
    finally:
        if not app.closed:
            await app.close()


async def test_internal_reuse_skipped_for_explicit_execution_id_and_legacy_create_unchanged(isolated_env):
    data_dir, _amp_home, ws = isolated_env
    app = AppService(data_dir, Runtime(), workspace=str(ws))
    try:
        # 1. Explicit executionSessionId bypasses _reusable_internal().
        first = await app.dispatch('session.create', {'workspace': str(ws), 'purpose': 'terminal-tool'})
        second = await app.dispatch(
            'session.create',
            {'workspace': str(ws), 'purpose': 'terminal-tool', 'executionSessionId': str(uuid.uuid4())},
        )
        assert second['result']['sessionId'] != first['result']['sessionId']

        # 2. Default session creation without executionSessionId omits runtimeSessionId.
        row = app._new_session({'workspace': str(ws), 'title': 'Legacy'}, new_root=True)
        assert 'runtimeSessionId' not in row
        assert native_execution_id(row) == row['id']
        assert has_decoupled_execution_id(row) is False

        # 3. Directory maps decoupled chat cleanly by (native_project, exec_id).
        conv_id, exec_id = str(uuid.uuid4()), str(uuid.uuid4())
        await app.dispatch('session.create', {'id': conv_id, 'executionSessionId': exec_id, 'workspace': str(ws)})
        proj = project_slug(str(ws))
        assert app.directory.resolve(exec_id)['id'] == conv_id
        assert [r['id'] for r in app.directory.select('native_project=? AND native_id=?', (proj, exec_id), limit=10)] == [conv_id]
    finally:
        await app.close()
