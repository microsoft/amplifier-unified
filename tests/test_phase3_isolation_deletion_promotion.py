"""Phase 3: concurrent-writer worktree isolation, ownership-aware deletion previews, and workspace promotion."""
import subprocess
from pathlib import Path

import pytest

from amplifier_web.service import AppError, AppService
from test_service import Runtime


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', '-C', str(path), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.name', 'Test User'], check=True)
    subprocess.run(['git', '-C', str(path), 'config', 'user.email', 'test@example.com'], check=True)
    (path / 'README.md').write_text('hello\n')
    subprocess.run(['git', '-C', str(path), 'add', 'README.md'], check=True)
    subprocess.run(['git', '-C', str(path), 'commit', '-q', '-m', 'init'], check=True)
    return subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()


async def test_delete_preview_reports_git_dirty_unpushed_and_linked_worktrees(tmp_path):
    """Managed chat deletion preview surfaces uncommitted changes, local-only
    commits, and linked managed worktrees with explicit warnings."""
    app = AppService(tmp_path / 'data', Runtime(), workspace=tmp_path / 'ws')
    (tmp_path / 'ws').mkdir(exist_ok=True)
    try:
        created = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'title': 'Scratch repo work'},
        )
        sid = created['result']['sessionId']
        session = app._session(sid)
        chat_files = Path(session['workspace'])

        # Create a child Git repo inside the managed chat folder with local-only commit + dirty/untracked file.
        repo = chat_files / 'demo-repo'
        head = _init_git_repo(repo)
        (repo / 'README.md').write_text('modified\n')
        (repo / 'scratch.txt').write_text('untracked\n')

        # Also create a linked managed worktree owned by this session.
        wt = app.worktrees.git.create(repo, command_id='wt-preview-1', session_id=sid, expected_commit=head)

        preview = (await app.dispatch('session.deletePreview', {'id': sid}))['result']
        assert len(preview['gitRepositories']) == 1
        repo_info = preview['gitRepositories'][0]
        assert Path(repo_info['path']).resolve() == repo.resolve()
        assert repo_info['dirty'] is True
        assert repo_info['untrackedCount'] == 1
        assert repo_info['unpushedCommits'] == 1
        assert repo_info['hasUpstream'] is False

        assert len(preview['linkedWorktrees']) == 1
        assert preview['linkedWorktrees'][0]['id'] == wt['id']

        warnings_text = '\n'.join(preview['warnings'])
        assert 'uncommitted changes' in warnings_text
        assert 'local-only commit' in warnings_text
        assert 'linked managed worktree' in warnings_text
    finally:
        await app.close()


async def test_promote_managed_chat_to_workspace_in_place(tmp_path):
    """Promoting a managed chat registers its folder as a workspace, removes
    managed-chat.json, keeps history/files intact, and preserves files on future delete."""
    ws = tmp_path / 'ws'
    ws.mkdir()
    app = AppService(tmp_path / 'data', Runtime(), workspace=ws)
    try:
        created = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'title': 'Prototype app'},
        )
        sid = created['result']['sessionId']
        session = app._session(sid)
        chat_files = Path(session['workspace'])
        (chat_files / 'app.py').write_text('print("hi")\n')
        assert (chat_files.parent / 'managed-chat.json').is_file()

        # Refuse promotion while busy.
        session['status'] = 'working'
        with pytest.raises(AppError, match='active work'):
            await app.dispatch('session.promoteToWorkspace', {'id': sid})
        session['status'] = 'idle'

        promoted = (await app.dispatch(
            'session.promoteToWorkspace',
            {'id': sid, 'name': 'Prototype Workspace'},
        ))['result']
        assert promoted['sessionId'] == sid
        assert promoted['workspace']['name'] == 'Prototype Workspace'
        assert promoted['workspace']['path'] == str(chat_files.resolve())
        assert promoted['workspace']['promotedFromManagedChat'] == sid
        assert not (chat_files.parent / 'managed-chat.json').exists()

        updated = app._session(sid)
        assert updated['location'] == {'kind': 'workspace'}
        assert updated['workspaceId'] == promoted['workspaceId']
        assert (chat_files / 'app.py').read_text() == 'print("hi")\n'

        # Promoting a second time fails cleanly because it is already a workspace chat.
        with pytest.raises(AppError, match='already in a workspace'):
            await app.dispatch('session.promoteToWorkspace', {'id': sid})

        # Verify preview -> promote -> stale confirmationToken fails closed and keeps files!
        created2 = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'title': 'Preview then promote'},
        )
        sid2 = created2['result']['sessionId']
        files2 = Path(app._session(sid2)['workspace'])
        (files2 / 'keep.txt').write_text('precious\n')
        stale_preview = (await app.dispatch('session.deletePreview', {'id': sid2}))['result']
        await app.dispatch('session.promoteToWorkspace', {'id': sid2, 'name': 'Kept Workspace'})
        with pytest.raises(AppError):
            await app.dispatch('session.delete', {'id': sid2, 'confirmationToken': stale_preview['confirmationToken']})
        assert (files2 / 'keep.txt').read_text() == 'precious\n'

        # Verify persistence failure rolls back both in-memory state AND marker cleanly.
        created3 = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'title': 'Rollback test'},
        )
        sid3 = created3['result']['sessionId']
        files3 = Path(app._session(sid3)['workspace'])
        orig_save = app._save_changes
        def failing_save(*args, **kwargs):
            raise RuntimeError('disk full')
        app._save_changes = failing_save
        try:
            with pytest.raises(RuntimeError, match='disk full'):
                await app.dispatch('session.promoteToWorkspace', {'id': sid3})
        finally:
            app._save_changes = orig_save
        assert app._session(sid3)['location'] == {'kind': 'managed'}
        assert (files3.parent / 'managed-chat.json').is_file()
        assert not (files3.parent / 'managed-chat.json.promoting').exists()

        # Verify idle parent with active child refuses promotion cleanly.
        child_row = {
            'id': 'child-active-1',
            'parentId': sid3,
            'workspace': str(files3.resolve()),
            'location': {'kind': 'managed'},
            'status': 'working',
        }
        app.state['sessions'].append(child_row)
        with pytest.raises(AppError, match='active work'):
            await app.dispatch('session.promoteToWorkspace', {'id': sid3})
        app.state['sessions'].remove(child_row)

        # Verify crash recovery when managed-chat.json.promoting was left behind BEFORE persistence.
        (files3.parent / 'managed-chat.json').rename(files3.parent / 'managed-chat.json.promoting')
        recovered = (await app.dispatch('session.promoteToWorkspace', {'id': sid3}))['result']
        assert recovered['sessionId'] == sid3
        assert app._session(sid3)['location'] == {'kind': 'workspace'}

        # Verify crash window AFTER persistence succeeds but before staged-marker cleanup:
        # retrying promotion must NOT restore managed-chat.json (must discard staged marker
        # and keep the folder protected as a workspace!).
        (files3.parent / 'managed-chat.json.promoting').write_text('{"stale": true}')
        with pytest.raises(AppError, match='already in a workspace'):
            await app.dispatch('session.promoteToWorkspace', {'id': sid3})
        assert not (files3.parent / 'managed-chat.json').exists()
        assert not (files3.parent / 'managed-chat.json.promoting').exists()
        preview3 = (await app.dispatch('session.deletePreview', {'id': sid3}))['result']
        assert 'All workspace files remain untouched' in preview3['description']
        # Ordinary non-promoted workspace must NEVER unlink an unrelated managed-chat.json.promoting file.
        ordinary = await app.dispatch('session.create', {'workspace': str(ws), 'title': 'Ordinary'})
        unrelated = ws.parent / 'managed-chat.json.promoting'
        unrelated.write_text('keep me')
        with pytest.raises(AppError, match='already in a workspace'):
            await app.dispatch('session.promoteToWorkspace', {'id': ordinary['result']['sessionId']})
        assert unrelated.read_text() == 'keep me'
    finally:
        await app.close()


async def test_delete_preview_surfaces_unknown_warning_on_git_error(tmp_path, monkeypatch):
    """Git inspection errors/timeouts must produce an explicit unknown warning, never clean."""
    from amplifier_web import managed_deletion
    app = AppService(tmp_path / 'data', Runtime(), workspace=tmp_path / 'ws')
    (tmp_path / 'ws').mkdir(exist_ok=True)
    try:
        created = await app.dispatch(
            'session.create',
            {'location': {'kind': 'managed'}, 'title': 'Broken git repo'},
        )
        sid = created['result']['sessionId']
        chat_files = Path(app._session(sid)['workspace'])
        repo = chat_files / 'broken-repo'
        _init_git_repo(repo)
        monkeypatch.setattr(
            managed_deletion,
            '_git_repo_risk',
            lambda path, deadline=None: {'path': str(path), 'status': 'unknown', 'error': 'TimeoutExpired'},
        )
        preview = (await app.dispatch('session.deletePreview', {'id': sid}))['result']
        assert preview['gitRepositories'][0]['status'] == 'unknown'
        assert any('could not be verified' in w for w in preview['warnings'])
    finally:
        await app.close()


async def test_coordination_create_auto_isolates_concurrent_git_writers(tmp_path):
    """Second concurrent worker in the same Git repo automatically gets a clean
    managed worktree unless isolation='shared' is passed; explicit isolation='worktree'
    always isolates; inspection errors with concurrent writers fail closed."""
    repo = tmp_path / 'project-repo'
    head = _init_git_repo(repo)
    # Dirty working tree must STILL isolate cleanly (clean mode uses HEAD commit).
    (repo / 'README.md').write_text('dirty edit\n')
    app = AppService(tmp_path / 'data', Runtime(), workspace=repo)
    try:
        created = await app.dispatch('session.create', {'workspace': str(repo), 'title': 'Manager'})
        manager_id = created['result']['sessionId']
        manager = app._session(manager_id)

        inspected = await app.collaboration._inspect_repo_for_isolation(manager, 'auto')
        assert inspected == {'root': str(repo.resolve()), 'head': head}

        # Single worker with isolation='auto' and no concurrent writer stays shared.
        assert app.collaboration._finalize_auto_worktree_execution(manager, 'auto', inspected) is None

        # Explicit isolation='worktree' always produces clean worktree execution.
        assert app.collaboration._finalize_auto_worktree_execution(manager, 'worktree', inspected) == {
            'kind': 'worktree',
            'repositoryPath': str(repo.resolve()),
            'expectedCommit': head,
        }

        # Add another active worker running in the same repo -> isolation='auto' auto-isolates.
        peer = (await app.dispatch('session.create', {'workspace': str(repo), 'title': 'Active Worker'}))['result']['sessionId']
        app._session(peer)['status'] = 'working'
        assert app.collaboration._finalize_auto_worktree_execution(manager, 'auto', inspected) == {
            'kind': 'worktree',
            'repositoryPath': str(repo.resolve()),
            'expectedCommit': head,
        }

        # Operational Git error with active sibling writer must fail closed (409), not fall open to shared.
        with pytest.raises(AppError, match='concurrent-writer isolation'):
            app.collaboration._finalize_auto_worktree_execution(
                manager, 'auto', {'error': 'git locked', 'cwd': str(repo.resolve())}
            )

        # Explicit isolation='shared' opts out cleanly even with a concurrent writer.
        assert app.collaboration._finalize_auto_worktree_execution(manager, 'shared', inspected) is None
    finally:
        await app.close()
