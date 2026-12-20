"""Windows and non-dir_fd fallback coverage for workspace placement."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from amplifier_web import workspace_placement
from amplifier_web.service import AppError, AppService

POSIX_ONLY = pytest.mark.skipif(sys.platform == 'win32', reason='POSIX dir_fd workspace placement')
WINDOWS_ONLY = pytest.mark.skipif(sys.platform != 'win32', reason='Native Windows workspace placement')


@pytest.fixture
async def app(tmp_path):
    initial = tmp_path / 'initial'
    initial.mkdir()
    service = AppService(tmp_path / 'data', workspace=initial)
    yield service
    await service.close()


def _receipt_path(data_dir: Path, command_id: str) -> Path:
    return data_dir / 'workspace-placement' / ('receipt-' + hashlib.sha256(command_id.encode()).hexdigest() + '.json')


def _disable_pinned_dir_fd(monkeypatch):
    monkeypatch.setattr(workspace_placement, '_PINNED_DIR_FD', False)


async def test_fallback_creates_nested_workspace_registers_and_replays(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'nested' / 'deep' / 'workspaces'
    plan = (await app.dispatch('workspace.prepare', {'name': 'Windows Demo', 'root': str(root)}))['result']
    assert plan['disposition'] == 'create'

    created = await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='win-create-1')
    target = Path(plan['path'])
    assert target.is_dir()
    assert created['result']['path'] == str(target)
    assert created['result']['outcome'] == 'created'
    assert len([row for row in app.state['workspaces'] if row['path'] == str(target)]) == 1

    receipt = json.loads(_receipt_path(app.data_dir, 'win-create-1').read_text())
    info = target.lstat()
    assert receipt['outcome'] == 'created'
    assert receipt['directoryIdentity'] == [info.st_dev, info.st_ino]

    # Same-command replay is idempotent at the service layer.
    duplicate = await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='win-create-1')
    assert duplicate['duplicate'] is True
    assert duplicate['result'] == created['result']

    # Fresh transport command ID for the same plan reuses the validated receipt without recreating.
    replayed = workspace_placement.create(app, plan['planId'], 'win-create-fresh-retry')
    assert replayed['path'] == str(target)
    assert replayed['outcome'] == 'created'
    assert replayed['directoryIdentity'] == [info.st_dev, info.st_ino]


async def test_fallback_recovery_refuses_replaced_directory(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'recovery-root'
    plan = (await app.dispatch('workspace.prepare', {'name': 'Recover Me', 'root': str(root)}))['result']
    receipt = workspace_placement.create(app, plan['planId'], 'win-crash-before-register')
    assert receipt['outcome'] == 'created'

    target = Path(plan['path'])
    target.rename(tmp_path / 'saved-original')
    target.mkdir()

    for retry_id in ('win-crash-before-register', 'win-fresh-retry'):
        with pytest.raises(ValueError, match='created folder changed'):
            workspace_placement.create(app, plan['planId'], retry_id)


async def test_fallback_refuses_changed_ancestor_before_allocation(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'existing-root'
    root.mkdir()
    plan = (await app.dispatch('workspace.prepare', {'name': 'Alpha', 'root': str(root)}))['result']

    root.rename(tmp_path / 'moved-root')
    root.mkdir()

    with pytest.raises(AppError, match='destination changed'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='ancestor-changed')
    assert not list(root.iterdir())
    assert not _receipt_path(app.data_dir, 'ancestor-changed').exists()


async def test_prepare_refuses_unavailable_root_without_looping(app, tmp_path, monkeypatch):
    root = tmp_path / 'missing-drive' / 'workspaces'
    original_exists = Path.exists

    def fake_exists(self):
        if self == root or self in root.parents:
            return False
        return original_exists(self)

    monkeypatch.setattr(Path, 'exists', fake_exists)
    with pytest.raises(ValueError, match='drive or network location is unavailable'):
        workspace_placement.prepare(app, {'name': 'Demo', 'root': str(root)})


async def test_fallback_refuses_existing_file_as_intermediate_parent(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    blocker = tmp_path / 'blocker'
    root = blocker / 'sub'
    plan = (await app.dispatch('workspace.prepare', {'name': 'Blocked', 'root': str(root)}))['result']

    blocker.write_text('keep me')
    with pytest.raises(AppError, match='Could not create this workspace'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='file-parent')

    receipt = json.loads(_receipt_path(app.data_dir, 'file-parent').read_text())
    assert receipt['outcome'] == 'unknown'
    assert blocker.read_text() == 'keep me'
    with pytest.raises(AppError, match='interrupted'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='file-parent-retry')


async def test_fallback_refuses_target_already_existing_and_marks_unknown(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'preexisting-target'
    root.mkdir()
    plan = (await app.dispatch('workspace.prepare', {'name': 'Taken', 'root': str(root)}))['result']

    target = Path(plan['path'])
    target.mkdir()
    (target / 'existing.txt').write_text('preserve')

    with pytest.raises(AppError, match='Could not create this workspace'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='already-exists')

    receipt = json.loads(_receipt_path(app.data_dir, 'already-exists').read_text())
    assert receipt['outcome'] == 'unknown'
    assert (target / 'existing.txt').read_text() == 'preserve'
    assert all(row['path'] != str(target) for row in app.state['workspaces'])
    with pytest.raises(AppError, match='interrupted'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='already-exists-retry')


async def test_fallback_post_creation_validation_failure_marks_unknown(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'post-check'
    root.mkdir()
    plan = (await app.dispatch('workspace.prepare', {'name': 'Moved', 'root': str(root)}))['result']
    target = Path(plan['path'])

    original_stat = Path.stat
    swapped = False

    def swap_after_lstat(self, *args, **kwargs):
        nonlocal swapped
        if not swapped and self == target and kwargs.get('follow_symlinks', True):
            swapped = True
            target.rename(tmp_path / 'moved-away')
            target.mkdir()
        return original_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, 'stat', swap_after_lstat)
    with pytest.raises(AppError, match='destination moved during creation'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='post-check-fail')

    assert swapped
    receipt = json.loads(_receipt_path(app.data_dir, 'post-check-fail').read_text())
    assert receipt['outcome'] == 'unknown'
    assert all(row['path'] != str(target) for row in app.state['workspaces'])


async def test_fallback_refuses_non_blank_starter_in_prepare_and_create(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'starter-root'
    root.mkdir()

    with pytest.raises(AppError, match='Workspace starters are not yet supported on this platform'):
        await app.dispatch('workspace.prepare', {'name': 'With Starter', 'root': str(root), 'starterId': 'development'})

    # A previously prepared plan carrying a starter is also refused before pending receipt creation.
    plan = (await app.dispatch('workspace.prepare', {'name': 'Blank First', 'root': str(root)}))['result']
    plan_file = app.data_dir / 'workspace-placement' / (plan['planId'] + '.json')
    saved = json.loads(plan_file.read_text())
    saved['starter'] = {'id': 'development', 'repositories': []}
    plan_file.write_text(json.dumps(saved))

    with pytest.raises(AppError, match='Workspace starters are not yet supported on this platform'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='starter-plan-create')
    assert not Path(plan['path']).exists()
    assert not _receipt_path(app.data_dir, 'starter-plan-create').exists()


@POSIX_ONLY
async def test_posix_capability_survives_monkeypatch_and_open_error_marks_unknown(app, tmp_path, monkeypatch):
    assert workspace_placement._PINNED_DIR_FD is True
    root = tmp_path / 'posix-open-err'
    root.mkdir()
    plan = (await app.dispatch('workspace.prepare', {'name': 'Open Fail', 'root': str(root)}))['result']

    original_open = os.open

    def fail_on_root(path, flags, *args, **kwargs):
        if Path(path) == root:
            raise PermissionError('simulated open failure')
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, 'open', fail_on_root)
    assert workspace_placement._PINNED_DIR_FD is True

    with pytest.raises(AppError, match='simulated open failure'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='posix-open-fail')

    receipt = json.loads(_receipt_path(app.data_dir, 'posix-open-fail').read_text())
    assert receipt['outcome'] == 'unknown'
    assert not Path(plan['path']).exists()


@POSIX_ONLY
async def test_posix_symlink_rejected_in_prepare_and_fallback_intermediate_parent(app, tmp_path, monkeypatch):
    _disable_pinned_dir_fd(monkeypatch)
    root = tmp_path / 'sym-root'
    root.mkdir()
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()

    # Symlink occupying proposed workspace name is rejected in prepare().
    (root / 'linked-name').symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(AppError, match='symbolic link or junction'):
        await app.dispatch('workspace.prepare', {'name': 'Linked Name', 'root': str(root)})

    # Symlink substituted as an intermediate parent is rejected in fallback create().
    nested_root = tmp_path / 'mid' / 'sub'
    plan = (await app.dispatch('workspace.prepare', {'name': 'Nested', 'root': str(nested_root)}))['result']
    (tmp_path / 'mid').symlink_to(elsewhere, target_is_directory=True)

    with pytest.raises(AppError, match='not a real directory'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='mid-symlink')

    receipt = json.loads(_receipt_path(app.data_dir, 'mid-symlink').read_text())
    assert receipt['outcome'] == 'unknown'
    assert not list(elsewhere.iterdir())


@WINDOWS_ONLY
async def test_native_windows_capability_mixed_case_and_unused_drive(app, tmp_path):
    assert workspace_placement._PINNED_DIR_FD is False
    actual_root = tmp_path / 'MiXeD_RoOt'
    actual_root.mkdir()
    typed_root = tmp_path / 'mixed_root' / 'SubDir'

    plan = (await app.dispatch('workspace.prepare', {'name': 'Win Native', 'root': str(typed_root)}))['result']
    assert plan['disposition'] == 'create'
    created = await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='win-native-1')
    target = Path(plan['path'])
    assert target.is_dir()
    assert created['result']['outcome'] == 'created'

    # Fresh-command replay validates the native NTFS directory identity.
    replayed = workspace_placement.create(app, plan['planId'], 'win-native-retry')
    assert replayed['outcome'] == 'created'
    assert Path(replayed['path']) == target

    # Unused drive letter fails promptly with a clear ValueError instead of looping.
    unused = next((letter for letter in 'ZYXWVUTSRQPONMLKJIHGFED' if not Path(f'{letter}:\\').exists()), None)
    assert unused is not None, 'Expected at least one unused drive letter on the Windows runner'
    with pytest.raises(ValueError, match='drive or network location is unavailable'):
        workspace_placement.prepare(app, {'name': 'Missing Drive', 'root': f'{unused}:\\missing\\workspaces'})


@WINDOWS_ONLY
async def test_native_windows_junction_rejected_in_prepare_and_create(app, tmp_path):
    import _winapi

    root = tmp_path / 'junction-root'
    root.mkdir()
    elsewhere = tmp_path / 'junction-target'
    elsewhere.mkdir()

    # Real junction occupying proposed workspace name is rejected in prepare().
    _winapi.CreateJunction(str(elsewhere), str(root / 'junc-name'))
    with pytest.raises(AppError, match='symbolic link or junction'):
        await app.dispatch('workspace.prepare', {'name': 'Junc Name', 'root': str(root)})

    # Real junction substituted as an intermediate parent is rejected in create().
    nested_root = tmp_path / 'junc-mid' / 'sub'
    plan = (await app.dispatch('workspace.prepare', {'name': 'Under Junction', 'root': str(nested_root)}))['result']
    _winapi.CreateJunction(str(elsewhere), str(tmp_path / 'junc-mid'))

    with pytest.raises(AppError, match='not a real directory'):
        await app.dispatch('workspace.create', {'planId': plan['planId']}, command_id='win-mid-junction')

    receipt = json.loads(_receipt_path(app.data_dir, 'win-mid-junction').read_text())
    assert receipt['outcome'] == 'unknown'
    assert not list(elsewhere.iterdir())
