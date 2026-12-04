"""Windows Reset participant seams; full Windows Reset remains unavailable.

Portable models check ownership and routing. Native cases qualify only private
snapshots/ordinary participant transactions, never archive or journal durability.
"""
import asyncio
from contextlib import contextmanager
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import uuid

import pytest
from filelock import FileLock

from amplifier_web import clean_start_reset as reset
from amplifier_web import linked_instances, notifications, recovery, terminal_devices, windows_files


class PrivateModel:
    def __init__(self):
        self.content, self.events, self.pins = {}, [], []
        self.error = None

    @contextmanager
    def directory(self, path, *, owned_root, create=False):
        assert path.is_relative_to(owned_root)
        self.events.append(('directory', path, owned_root, create))
        self.pins.append(path)
        model = self
        class Pinned:
            def identity(self):
                return ('native-parent', str(path), 'acl')

            def file_identity(self, name):
                assert name == 'app.sqlite3'
                return ('native-sqlite', 'acl')

            def read_private(self, name, *, limit):
                assert path in model.pins and limit == 1024 * 1024
                if model.error:
                    raise model.error
                if path / name not in model.content:
                    raise FileNotFoundError(path / name)
                return model.content[path / name]

            @contextmanager
            def lock_file(self, name):
                assert path in model.pins
                model.events.append(('pin-lock', path / name))
                try:
                    yield
                finally:
                    model.events.append(('unpin-lock', path / name))

        try:
            yield Pinned()
        finally:
            self.pins.remove(path)
            self.events.append(('close-directory', path))

    @contextmanager
    def lock(self, path, **kwargs):
        assert Path(path).parent in self.pins
        self.events.append(('lock', Path(path), kwargs))
        try:
            yield
        finally:
            self.events.append(('unlock', Path(path)))

    def write(self, path, content, *, owned_root):
        assert path.is_relative_to(owned_root)
        self.events.append(('write', path, owned_root))
        self.content[path] = content.encode() if isinstance(content, str) else content


@pytest.fixture
def private(monkeypatch):
    model = PrivateModel()
    monkeypatch.setattr(windows_files, 'directory', model.directory)
    return model


@pytest.mark.parametrize('apply', [False, True])
async def test_native_preview_and_apply_remain_closed_before_any_participant(monkeypatch, apply):
    service = SimpleNamespace(lock=asyncio.Lock(), state={}, _publish_changes=lambda **kwargs: None)
    manager = SimpleNamespace(service=service)
    monkeypatch.setattr(reset, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(reset, '_owner', lambda *args: ('one', 'ui', None))
    monkeypatch.setattr(reset, '_snapshot', lambda *args: pytest.fail('native Reset remains closed'))
    monkeypatch.setattr(reset, '_check', lambda *args: pytest.fail('native Apply remains closed'))
    if apply:
        with pytest.raises(reset.CleanStartUnchanged, match='not available on Windows'):
            await reset._reset(manager, {'parts': ['cleanStart'], 'apply': True}, 'one', {})
    else:
        await reset._reset(manager, {'parts': ['cleanStart']}, 'one', {})
        assert service.state['maintenance']['resetPreview']['allowed'] is False
        assert manager.clean_start_review is None


def test_native_snapshot_and_removal_keep_the_same_exact_owner_until_effect(tmp_path, monkeypatch):
    monkeypatch.setattr(reset, 'os', SimpleNamespace(name='nt'))
    path = tmp_path / 'config/key'
    expected = {'parents': [('root', 'acl')], 'identity': ('native-file', 'acl'), 'content': b'private'}
    calls, active = [], []
    class Pinned:
        def identity(self):
            return expected['parents']

        @contextmanager
        def removal_private(self, name, checksum, *, expected_identity):
            import hashlib
            assert active and name == path.name
            assert expected_identity == expected['identity']
            assert checksum == hashlib.sha256(expected['content']).hexdigest()
            yield lambda: calls.append('exact-handle-removal')

    @contextmanager
    def snapshot(actual, *, owned_root, limit):
        assert actual == path and owned_root == tmp_path and limit == reset.LIMIT
        active.append(True)
        try:
            yield copy.deepcopy(expected), Pinned()
        finally:
            active.pop()
            calls.append('pins-closed')
    monkeypatch.setattr(windows_files, 'private_snapshot', snapshot)
    assert reset.private_snapshot(path, tmp_path) == expected
    with pytest.raises(ValueError, match='changed'):
        reset.forget_file(path, tmp_path, {**expected, 'identity': ('replacement',)})
    assert 'exact-handle-removal' not in calls
    reset.forget_file(path, tmp_path, expected)
    assert calls[-2:] == ['exact-handle-removal', 'pins-closed']
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('owner', [notifications, terminal_devices])
def test_native_optional_read_is_bounded_and_does_not_create_or_reset_on_refusal(tmp_path, monkeypatch, private, owner):
    monkeypatch.setattr(owner, 'os', SimpleNamespace(name='nt'))
    obj = (owner.Notifications(tmp_path) if owner is notifications
           else owner.TerminalDevices(tmp_path, create=False))
    obj.read()
    assert all(not event[3] for event in private.events if event[0] == 'directory')
    private.error = PermissionError('foreign ACL')
    with pytest.raises(PermissionError, match='ACL'):
        obj.read()
    assert not private.content and not list(tmp_path.iterdir())


@pytest.mark.parametrize('owner', [linked_instances, terminal_devices])
def test_native_participant_keeps_ordinary_lock_policy_inside_private_pins(tmp_path, monkeypatch, private, owner):
    monkeypatch.setattr(owner, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(owner, 'FileLock', private.lock)
    monkeypatch.setattr(owner, 'write_private', private.write)
    obj = (owner.LinkStore(tmp_path) if owner is linked_instances
           else owner.TerminalDevices(tmp_path, create=False))
    with obj.transaction() as state:
        state['devices' if owner is terminal_devices else 'commands'] = {}
    names = [event[0] for event in private.events]
    assert names.index('pin-lock') < names.index('lock') < names.index('write') < names.index('unlock')
    assert names.index('unlock') < names.index('unpin-lock') < len(names) - 1
    assert names[-1] == 'close-directory' and not private.pins
    options = next(event[2] for event in private.events if event[0] == 'lock')
    assert options == ({'timeout': 0, 'mode': 0o600} if owner is linked_instances else {})
    assert next(event[2] for event in private.events if event[0] == 'write') == tmp_path


def test_native_preference_snapshot_uses_live_database_metadata_and_parent_acl(tmp_path, monkeypatch, private):
    monkeypatch.setattr(recovery, 'os', SimpleNamespace(name='nt'))
    manager = SimpleNamespace(service=SimpleNamespace(data_dir=tmp_path,
        state={'settings': {}}, appearance=SimpleNamespace(reset_snapshot=lambda: {'appearance': True})),
        notifications=SimpleNamespace(reset_snapshot=lambda: {'notifications': True}))
    snapshot = recovery._preference_snapshot(manager)
    assert snapshot['home'] == {'path': str(tmp_path), 'parents': ('native-parent', str(tmp_path), 'acl'),
                                'database': ('native-sqlite', 'acl')}
    assert not list(tmp_path.iterdir())
    assert all(not event[3] for event in private.events if event[0] == 'directory')


def test_native_link_capacity_refuses_before_private_publication(tmp_path, monkeypatch, private):
    monkeypatch.setattr(linked_instances, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(linked_instances, 'FileLock', private.lock)
    monkeypatch.setattr(linked_instances, 'write_private', private.write)
    store = linked_instances.LinkStore(tmp_path)
    with store.transaction():
        pass
    before = dict(private.content)
    private.events.clear()
    with pytest.raises(linked_instances.AppError) as error:
        with store.transaction() as state:
            state['commands']['test'] = 'x' * (1024 * 1024)
    assert error.value.code == 'link_capacity'
    assert private.content == before
    assert not any(event[0] == 'write' for event in private.events)


@pytest.fixture
def native_home():
    if os.name != 'nt':
        pytest.skip('requires real Windows NTFS/ACLs and FileLock')
    root = windows_files.address(Path.home() / ('.unified-reset-seam-' + uuid.uuid4().hex))
    with windows_files.directory(root, owned_root=root, create=True):
        pass
    try:
        yield root
    finally:
        shutil.rmtree(root)


def test_native_participant_save_read_and_snapshot_bind_private_home(native_home):
    notify = notifications.Notifications(native_home)
    notify.save({'preview': True})
    before = notify.reset_snapshot()
    assert before['present'] and json.loads(before['text'])['preview']
    assert notify.reset_snapshot() == before
    device = terminal_devices.TerminalDevices(native_home)
    identity = uuid.uuid4().hex
    grant, _expires = device.grant('owned test', identity)
    assert identity in device.read()['grants'] and grant not in device.path.read_text()
    assert device.clean_start_snapshot()['content'] is not None
    store = linked_instances.LinkStore(native_home)
    with store.transaction() as state:
        original = copy.deepcopy(state)
    with store.transaction() as state:
        assert state == original
    # No Reset Apply or directory-fsync claim is made by ordinary transactions.


def test_native_lock_pin_uses_existing_filelock_contention_and_preserves_metadata(native_home):
    path = native_home / 'participant.lock'
    with windows_files.directory(native_home, owned_root=native_home) as pinned:
        pinned.publish_private(path.name, b'owner metadata')
        with pinned.lock_file(path.name):
            with FileLock(path, timeout=0):
                result = subprocess.run([sys.executable, '-I', '-c',
                    'import sys; from filelock import FileLock, Timeout\n'
                    'try:\n with FileLock(sys.argv[1], timeout=0): pass\n'
                    'except Timeout: sys.exit(9)\n', str(path)], capture_output=True, timeout=10)
                assert result.returncode == 9, result.stderr.decode(errors='replace')
                with pytest.raises(OSError):
                    pinned.publish_private(path.name, b'replacement', replace=True)
            assert path.read_bytes() == b'owner metadata'
            with FileLock(path, timeout=0):
                pass
        assert path.read_bytes() == b'owner metadata'
