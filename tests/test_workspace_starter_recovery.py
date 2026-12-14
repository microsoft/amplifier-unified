"""Regression tests for non-procfs/macOS Git execution, scaffold errors, and rootGit recovery."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import subprocess

from amplifier_worktrees.git import atomic
import pytest

from amplifier_web import workspace_provisioning as provisioning
from amplifier_web.service import AppError, AppService


@pytest.fixture
async def service(tmp_path):
    folder = tmp_path / 'initial'
    folder.mkdir()
    value = AppService(tmp_path / 'data', workspace=folder)
    yield value
    await value.close()


async def _settle(service):
    for _ in range(300):
        row = next(w for w in service.state['workspaces'] if w['id'] == service.state['selectedWorkspaceId'])
        if row.get('setup', {}).get('status') not in {'pending', 'running'}:
            return row
        await asyncio.sleep(0.01)
    raise AssertionError('Starter setup did not settle')


async def _create(service, starter_id, name):
    prepared = await service.dispatch('workspace.prepare', {'name': name, 'starterId': starter_id})
    plan = prepared['result']
    await service.dispatch(
        'workspace.create',
        {'planId': plan['planId'], 'fromDraft': True},
        command_id='create-' + name,
    )
    return await _settle(service)


def _local_git(path):
    path.mkdir()
    subprocess.run(['git', 'init', '-b', 'trunk', str(path)], check=True, capture_output=True)
    (path / 'source.txt').write_text('version one')
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)
    subprocess.run(
        [
            'git',
            '-C',
            str(path),
            '-c',
            'user.name=Fixture',
            '-c',
            'user.email=fixture@example.test',
            'commit',
            '-m',
            'Initial',
        ],
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD']).decode().strip()


async def test_non_procfs_macos_path_provisions_root_git_and_clones(service, tmp_path, monkeypatch):
    """Force the macOS/non-procfs fchdir trampoline path through rootGit init, check-ignore, and repo clone."""
    monkeypatch.setattr(provisioning, '_uses_proc_self_fd', lambda: False)
    origin = tmp_path / 'origin-repo'
    expected_sha = _local_git(origin)
    gitconfig = tmp_path / 'gitconfig'
    gitconfig.write_text(
        f'[url "{origin}"]\n\tinsteadOf = https://example.invalid/repo.git\n[protocol "file"]\n\tallow = always\n'
    )
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', str(gitconfig))
    original_raw_git = provisioning._raw_git

    def allow_local_file_transport(fd, *args, overrides=(), **kwargs):
        if 'clone' in args:
            overrides = (*overrides, '-c', 'protocol.file.allow=always')
        return original_raw_git(fd, *args, overrides=overrides, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', allow_local_file_transport)
    starter = (
        await service.dispatch(
            'workspace.starters.save',
            {
                'starter': {
                    'name': 'macOS full starter',
                    'instructions': 'Workspace instructions',
                    'scratch': True,
                    'rootGit': True,
                    'repositories': [{'url': 'https://example.invalid/repo.git', 'directory': 'repo'}],
                }
            },
        )
    )['result']
    row = await _create(service, starter['id'], 'Mac Starter')
    folder = Path(row['path'])
    assert row['setup']['status'] == 'ready'
    assert row['setup']['scaffolded'] is True
    assert row['setup']['rootGit']['status'] == 'ready'
    assert row['setup']['repositories'][0]['status'] == 'ready'
    assert row['setup']['repositories'][0]['sha'] == expected_sha
    assert (folder / '.git/info/exclude').read_text() == provisioning._WORKSPACE_GIT_EXCLUDE
    assert (folder / 'repo/source.txt').read_text() == 'version one'
    # Chat creation must succeed once scaffolded.
    await service.dispatch('session.create', {})


def test_non_procfs_trampoline_does_not_swallow_exec_failure_when_allow_missing(tmp_path, monkeypatch):
    """Exit 127 from missing git binary must raise even when allow_missing=True."""
    monkeypatch.setattr(provisioning, '_uses_proc_self_fd', lambda: False)
    monkeypatch.setenv('PATH', str(tmp_path / 'empty-bin'))
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(ValueError, match='Git could not be started'):
            provisioning._raw_git(fd, 'check-ignore', '--no-index', '--', '.env', allow_missing=True)
    finally:
        os.close(fd)


@pytest.mark.parametrize('legacy_status', ['failed', 'partial'])
async def test_root_git_empty_dir_wedged_receipt_recovers_via_reconcile_and_retry(service, monkeypatch, legacy_status):
    """Legacy wedged macOS receipt (empty .git, rootGit=unknown, unscaffolded) recovers via reconcile -> retry."""
    original = provisioning._raw_git

    def fail_init(fd, *args, **kwargs):
        if 'init' in args:
            raise OSError(20, 'Not a directory', '/dev/fd/9')
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', fail_init)
    starter = (
        await service.dispatch(
            'workspace.starters.save',
            {'starter': {'name': 'Wedged Git', 'instructions': 'Notes', 'scratch': True, 'rootGit': True}},
        )
    )['result']
    row = await _create(service, starter['id'], f'Wedged {legacy_status}')
    folder = Path(row['path'])
    assert row['setup']['status'] == 'failed'
    assert row['setup']['rootGit']['status'] == 'unknown'
    assert not row['setup'].get('scaffolded')
    assert (folder / '.git').is_dir() and list((folder / '.git').iterdir()) == []

    if legacy_status == 'partial':
        # Simulate a receipt that ran the old reconcile() before this fix (status became 'partial').
        target = provisioning.receipt_path(service.data_dir, row['setupId'])
        saved = json.loads(target.read_text())
        saved['status'] = 'partial'
        atomic(target, saved)
        row['setup'] = saved

    # Chat start reports an honest setup failure instead of "still preparing".
    with pytest.raises(AppError, match='did not finish setup') as exc_info:
        await service.dispatch('session.create', {})
    assert 'still preparing' not in str(exc_info.value)

    # Direct retry without inspection is still refused.
    monkeypatch.setattr(provisioning, '_raw_git', original)
    with pytest.raises(AppError, match='not replayed'):
        await service.dispatch(
            'workspace.setup.retry',
            {'workspaceId': row['id'], 'expectedRevision': row['setup']['revision']},
        )

    # Reconcile inspects empty .git read-only and marks rootGit pending for retry.
    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-empty')
    )['result']
    assert inspected['inspectionStatus'] == 'complete'
    assert inspected['rootGit']['status'] == 'pending'
    assert inspected['status'] == 'partial'
    assert inspected['error'] is None

    # Chat start while reconciled-but-not-yet-retried instructs user to retry unfinished setup.
    with pytest.raises(AppError, match='retry unfinished setup') as exc_info:
        await service.dispatch('session.create', {})
    assert 'still preparing' not in str(exc_info.value)

    # Retry now succeeds, initializes .git, sets scaffolded=True, avoids duplicate files, and unblocks chat creation.
    await service.dispatch(
        'workspace.setup.retry',
        {'workspaceId': row['id'], 'expectedRevision': inspected['revision']},
        command_id='retry-empty',
    )
    recovered = await _settle(service)
    assert recovered['setup']['status'] == 'ready'
    assert recovered['setup']['scaffolded'] is True
    assert recovered['setup']['rootGit']['status'] == 'ready'
    file_paths = [item['path'] for item in recovered['setup']['files']]
    assert len(file_paths) == len(set(file_paths))
    assert {'path': 'SCRATCH.md', 'status': 'created'} in recovered['setup']['files']
    await service.dispatch('session.create', {})


async def test_root_git_removed_by_user_recovers_via_reconcile_and_retry(service, monkeypatch):
    """If the user removed the empty .git folder, reconcile -> retry recreates and completes setup."""
    original = provisioning._raw_git

    def fail_init(fd, *args, **kwargs):
        if 'init' in args:
            raise OSError(20, 'Not a directory')
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', fail_init)
    starter = (
        await service.dispatch('workspace.starters.save', {'starter': {'name': 'Removed Git', 'rootGit': True}})
    )['result']
    row = await _create(service, starter['id'], 'Removed Git')
    folder = Path(row['path'])
    (folder / '.git').rmdir()

    monkeypatch.setattr(provisioning, '_raw_git', original)
    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-absent')
    )['result']
    assert inspected['rootGit']['status'] == 'pending'
    assert 'directoryIdentity' not in inspected['rootGit']

    await service.dispatch(
        'workspace.setup.retry',
        {'workspaceId': row['id'], 'expectedRevision': inspected['revision']},
        command_id='retry-absent',
    )
    recovered = await _settle(service)
    assert recovered['setup']['status'] == 'ready'
    assert recovered['setup']['scaffolded'] is True
    assert recovered['setup']['rootGit']['status'] == 'ready'
    assert (folder / '.git/HEAD').is_file()


async def test_root_git_changed_after_reconcile_reverts_to_unknown_not_wedged_pending(service, monkeypatch):
    """If .git changes between reconcile (pending) and retry, retry transitions rootGit back to unknown."""
    original = provisioning._raw_git

    def fail_init(fd, *args, **kwargs):
        if 'init' in args:
            raise OSError(20, 'Not a directory')
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', fail_init)
    starter = (
        await service.dispatch('workspace.starters.save', {'starter': {'name': 'Tamper Git', 'rootGit': True}})
    )['result']
    row = await _create(service, starter['id'], 'Tamper Git')
    folder = Path(row['path'])

    monkeypatch.setattr(provisioning, '_raw_git', original)
    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-tamper-1')
    )['result']
    assert inspected['rootGit']['status'] == 'pending'

    # Put an unexpected file into .git before retry runs.
    (folder / '.git/unexpected').write_text('keep me')
    await service.dispatch(
        'workspace.setup.retry',
        {'workspaceId': row['id'], 'expectedRevision': inspected['revision']},
        command_id='retry-tamper-1',
    )
    failed = await _settle(service)
    assert failed['setup']['status'] == 'failed'
    assert failed['setup']['rootGit']['status'] == 'unknown'
    assert (folder / '.git/unexpected').read_text() == 'keep me'

    # Reconcile refuses the non-empty uninitialized .git without suggesting blind deletion.
    again = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-tamper-2')
    )['result']
    assert again['status'] == 'failed'
    assert again['rootGit']['status'] == 'unknown'
    assert 'not a valid Git repository' in again['rootGit']['note']
    assert 'Preserve and review .git' in again['rootGit']['note']
    assert 'remove .git' not in again['rootGit']['note']
    assert 'credentials' not in again['rootGit']['note']

    # Once the user removes the bogus .git, reconcile -> retry completes cleanly.
    (folder / '.git/unexpected').unlink()
    final_inspect = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-tamper-3')
    )['result']
    assert final_inspect['rootGit']['status'] == 'pending'
    await service.dispatch(
        'workspace.setup.retry',
        {'workspaceId': row['id'], 'expectedRevision': final_inspect['revision']},
        command_id='retry-tamper-2',
    )
    done = await _settle(service)
    assert done['setup']['status'] == 'ready'
    assert done['setup']['rootGit']['status'] == 'ready'


async def test_root_git_preserved_gitignore_conflict_recovers_only_when_exclusions_and_info_exclude_hold(
    service, monkeypatch
):
    """Case C: reconcile qualifies initialized .git only when info/exclude matches and .gitignore has no negations."""
    original_run = provisioning.run

    def seed_conflicting_gitignore(home, identity, progress=None):
        setup = provisioning.inspect(home, identity)
        (Path(setup['path']) / '.gitignore').write_text('!secret.pem\n')
        return original_run(home, identity, progress)

    monkeypatch.setattr(provisioning, 'run', seed_conflicting_gitignore)
    starter = (
        await service.dispatch('workspace.starters.save', {'starter': {'name': 'Conflict Git', 'rootGit': True}})
    )['result']
    row = await _create(service, starter['id'], 'Conflict Git')
    folder = Path(row['path'])
    assert row['setup']['status'] == 'failed'
    assert row['setup']['rootGit']['status'] == 'unknown'
    monkeypatch.setattr(provisioning, 'run', original_run)

    # While !secret.pem remains in .gitignore (even with a leading UTF-8 BOM), reconcile refuses.
    (folder / '.gitignore').write_bytes(b'\xef\xbb\xbf!secret.pem\n')
    still_bad = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-neg')
    )['result']
    assert still_bad['rootGit']['status'] == 'unknown'
    assert '.gitignore' in still_bad['rootGit']['note']

    # Fixing .gitignore alone is NOT enough if .git/info/exclude was altered.
    (folder / '.gitignore').write_text(provisioning._WORKSPACE_GIT_EXCLUDE)
    saved_exclude = (folder / '.git/info/exclude').read_text()
    (folder / '.git/info/exclude').write_text('# altered\n')
    missing_local_rules = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-excl')
    )['result']
    assert missing_local_rules['rootGit']['status'] == 'unknown'
    assert 'info/exclude' in missing_local_rules['rootGit']['note']

    # Restoring expected info/exclude allows reconcile -> ready and retry -> scaffolded ready.
    (folder / '.git/info/exclude').write_text(saved_exclude)
    qualified = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-ok')
    )['result']
    assert qualified['rootGit']['status'] == 'ready'
    assert qualified['status'] == 'partial'
    assert qualified['error'] is None

    await service.dispatch(
        'workspace.setup.retry',
        {'workspaceId': row['id'], 'expectedRevision': qualified['revision']},
        command_id='retry-ok',
    )
    done = await _settle(service)
    assert done['setup']['status'] == 'ready'
    assert done['setup']['scaffolded'] is True
    assert done['setup']['rootGit']['status'] == 'ready'


async def test_interrupted_setup_and_running_root_git_error_message_and_reconcile(service):
    """Interrupted unscaffolded setup reports interruption accurately and reconciles persisted running rootGit."""
    starter = (
        await service.dispatch('workspace.starters.save', {'starter': {'name': 'Interrupted', 'rootGit': True}})
    )['result']
    row = await _create(service, starter['id'], 'Interrupted Git')
    folder = Path(row['path'])
    target = provisioning.receipt_path(service.data_dir, row['setupId'])
    # Simulate a crash mid-init: .git is empty, rootGit is still 'running', scaffolded is unset.
    for child in list((folder / '.git').iterdir()):
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    info = os.stat(folder / '.git')
    saved = json.loads(target.read_text())
    saved.pop('scaffolded', None)
    saved['status'] = 'interrupted'
    saved['error'] = 'Setup was interrupted. No operations were replayed.'
    saved['rootGit'] = {'status': 'running', 'directoryIdentity': [info.st_dev, info.st_ino]}
    atomic(target, saved)

    with pytest.raises(AppError, match='interrupted before finishing setup') as exc_info:
        await service.dispatch('session.create', {})
    assert 'still preparing' not in str(exc_info.value)

    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-running')
    )['result']
    assert inspected['rootGit']['status'] == 'pending'
    assert inspected['error'] is None


async def test_reconcile_root_git_preserves_remaining_repository_error(service, monkeypatch):
    """Clearing a resolved rootGit error during reconcile must keep any unresolved repository error visible."""
    original = provisioning._raw_git

    def fail_init(fd, *args, **kwargs):
        if 'init' in args:
            raise OSError(20, 'Not a directory')
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', fail_init)
    starter = (
        await service.dispatch(
            'workspace.starters.save',
            {
                'starter': {
                    'name': 'Mixed',
                    'rootGit': True,
                    'repositories': [{'url': 'https://example.invalid/repo.git', 'directory': 'repo'}],
                }
            },
        )
    )['result']
    row = await _create(service, starter['id'], 'Mixed Failure')
    target = provisioning.receipt_path(service.data_dir, row['setupId'])
    saved = json.loads(target.read_text())
    saved['repositories'][0].update(status='failed', error='Repository access failed.')
    atomic(target, saved)

    monkeypatch.setattr(provisioning, '_raw_git', original)
    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-mixed')
    )['result']
    assert inspected['rootGit']['status'] == 'pending'
    assert inspected['error'] == 'Repository access failed.'


async def test_reconcile_stat_oserror_and_malformed_receipt_scaffold_guard(service, monkeypatch):
    """Non-ENOENT OSError in reconcile records unknown cleanly, and malformed receipts do not 500 chat creation."""
    starter = (
        await service.dispatch(
            'workspace.starters.save',
            {
                'starter': {
                    'name': 'Stat Error',
                    'rootGit': True,
                    'repositories': [{'url': 'https://example.invalid/repo.git', 'directory': 'repo'}],
                }
            },
        )
    )['result']
    original = provisioning._raw_git

    def fail_init(fd, *args, **kwargs):
        if 'init' in args:
            raise OSError(20, 'Not a directory')
        return original(fd, *args, **kwargs)

    monkeypatch.setattr(provisioning, '_raw_git', fail_init)
    row = await _create(service, starter['id'], 'Stat Error')
    monkeypatch.setattr(provisioning, '_raw_git', original)

    real_stat = provisioning.os.stat

    def fail_git_stat(path, *args, **kwargs):
        if path == '.git':
            raise PermissionError(13, 'Permission denied', '.git')
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(provisioning.os, 'stat', fail_git_stat)
    inspected = (
        await service.dispatch('workspace.setup.reconcile', {'workspaceId': row['id']}, command_id='reconcile-eperm')
    )['result']
    assert inspected['status'] == 'failed'
    assert inspected['rootGit']['status'] == 'unknown'
    assert 'Preserve and review .git' in inspected['rootGit']['note']
    monkeypatch.setattr(provisioning.os, 'stat', real_stat)

    # Non-string error / non-dict rootGit / unreconciled repo must raise 409 (never AttributeError/500)
    # and must NOT tell the user to retry when an unreconciled repository blocks retry.
    target = provisioning.receipt_path(service.data_dir, row['setupId'])
    saved = json.loads(target.read_text())
    saved.update(status='partial', error={'unexpected': True}, rootGit='invalid')
    saved['repositories'][0]['status'] = 'unknown'
    atomic(target, saved)
    with pytest.raises(AppError, match='did not finish setup') as exc_info:
        await service.dispatch('session.create', {})
    assert exc_info.value.status == 409
    assert 'retry unfinished setup' not in str(exc_info.value)
