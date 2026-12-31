"""Windows Reset participants and bounded combined service qualification.

Portable models check ownership and routing. Native cases qualify private
snapshots/ordinary participant transactions. Combined cases use the actual app
factory and process token; they are not installed ordinary-user acceptance.
The test-only flush discriminator
records API behavior; it cannot prove archive or journal power-loss durability.
"""
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
import copy
import ctypes as C
import hashlib
from importlib import metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
import tomllib
import uuid

import pytest
from filelock import FileLock

from amplifier_web import clean_start_reset as reset
from amplifier_web import linked_instances, notifications, recovery, terminal_devices, windows_files
from client_records import without_activity_clocks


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


def test_native_snapshot_and_removal_keep_the_same_exact_owner_until_effect(tmp_path, monkeypatch):
    monkeypatch.setattr(reset, 'os', SimpleNamespace(name='nt'))
    path = tmp_path / 'config/key'
    expected = {'parents': [('root', 'acl')], 'identity': ('native-file', 'acl'), 'content': b'private'}
    calls, active = [], []
    class Pinned:
        def identity(self):
            return expected['parents']

        def flush(self):
            assert active
            calls.append('parent-flush')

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
    assert calls[-3:] == ['exact-handle-removal', 'parent-flush', 'pins-closed']
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize('present', [False, True])
def test_native_forget_reports_post_removal_flush_failure_but_never_flushes_absence(tmp_path, monkeypatch, present):
    monkeypatch.setattr(reset, 'os', SimpleNamespace(name='nt'))
    expected = {'parents': 'exact-parent', 'identity': 'exact-file',
                'content': b'synthetic' if present else None}
    events = []
    class Pinned:
        def identity(self):
            return expected['parents']
        @contextmanager
        def removal_private(self, *args, **kwargs):
            yield lambda: events.append('removed')
        def flush(self):
            events.append('flush-refused')
            raise OSError('flush refused after removal')
    @contextmanager
    def snapshot(*args, **kwargs):
        yield expected, Pinned()
    monkeypatch.setattr(windows_files, 'private_snapshot', snapshot)
    if present:
        with pytest.raises(OSError, match='after removal'):
            reset.forget_file(tmp_path / 'credential', tmp_path, expected)
        assert events == ['removed', 'flush-refused']
    else:
        reset.forget_file(tmp_path / 'credential', tmp_path, expected)
        assert not events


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
    assert options == ({'timeout': 0, 'mode': 0o600, 'preserve_lock_file': True}
                       if owner is linked_instances else {'preserve_lock_file': True})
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
            identity = pinned.file_identity(path.name)
            with FileLock(path, timeout=0, preserve_lock_file=True):
                result = subprocess.run([sys.executable, '-I', '-c',
                    'import sys; from filelock import FileLock, Timeout\n'
                    'try:\n with FileLock(sys.argv[1], timeout=0, preserve_lock_file=True): pass\n'
                    'except Timeout: sys.exit(9)\n', str(path)], capture_output=True, timeout=10)
                assert result.returncode == 9, result.stderr.decode(errors='replace')
                with pytest.raises(OSError):
                    pinned.publish_private(path.name, b'replacement', replace=True)
            assert path.read_bytes() == b'owner metadata' and pinned.file_identity(path.name) == identity
            with FileLock(path, timeout=0, preserve_lock_file=True):
                pass
        assert path.read_bytes() == b'owner metadata' and pinned.file_identity(path.name) == identity


@pytest.fixture
def participant_home(request, tmp_path):
    """Use real file owners on each OS; a POSIX result is not native evidence."""
    if os.name == 'nt':
        return request.getfixturevalue('native_home')
    home = tmp_path / 'participant'
    home.mkdir(mode=0o700)
    return home


@pytest.fixture
def combined_home(request, tmp_path, monkeypatch):
    """The same service cases use actual filesystem owners on either platform."""
    if os.name == 'nt':
        root = request.getfixturevalue('native_retention_process').root
    else:
        root = tmp_path / 'combined'
        root.mkdir(mode=0o700)
    account, shared = root / 'account', root / 'account' / '.amplifier'
    for path in (account, shared, root / 'app', root / 'workspace'):
        if os.name == 'nt':
            with windows_files.directory(path, owned_root=root, create=True):
                pass
        else:
            path.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(account))
    monkeypatch.setenv('USERPROFILE', str(account))
    monkeypatch.setenv('AMPLIFIER_HOME', str(shared))
    # These are synthetic values. Reset must forget only its loaded copy and
    # retain the external override; monkeypatch restores the prior environment.
    from amplifier_web.host import config
    monkeypatch.setattr(config, '_KEY_FILE_VALUES', {})
    monkeypatch.delenv('RESET_COMBINED_KEY', raising=False)
    monkeypatch.setenv('RESET_COMBINED_EXTERNAL', 'external-override')
    try:
        yield root
    finally:
        if os.name != 'nt':
            shutil.rmtree(root)  # Native removal/identity has its own fixture receipt.


@asynccontextmanager
async def _combined_service(root):
    from aiohttp.test_utils import TestClient, TestServer
    from amplifier_web.server import create_app
    from test_service import Runtime
    served = await create_app(root / 'app', workspace=root / 'workspace', runtime=Runtime(),
        voice=False, preload_providers=False, background_updates=False, background_work=False)
    client = TestClient(TestServer(served))
    try:
        await client.start_server()
        service = served['service']
        service.clients.attach('one')
        service.clients.attach('two')
        yield served, client
    finally:
        # Includes server tasks, real service owners and SQLite, before the
        # private native root is removed or the process default owner restored.
        await client.close()
        if not served['service'].closed:
            await served['service'].close()


async def _combined_seed(served):
    from amplifier_web import auth
    from amplifier_web.deployment import write_private
    from amplifier_web.host import config
    from amplifier_web.smart_tools import configuration_key
    service = served['service']
    store = service.management.settings
    store.update(service.data_dir, 'global', lambda value: value.update(
        config={'providers': [{'id': 'openai', 'module': 'provider-openai',
            'config': {'api_key': '${RESET_COMBINED_KEY}'}}], 'keep': True},
        unknownSetting={'retained': True}, module_sources={'keep': 'retained-source'}))
    write_private(store.shared_home / 'keys.env',
        'RESET_COMBINED_KEY=synthetic-secret\nRESET_COMBINED_EXTERNAL=saved-copy\n',
        owned_root=store.shared_home)
    config._load_keys(store.shared_home / 'keys.env')
    service.management.notifications.save({'enabled': True, 'topic': 'synthetic-topic',
                                          'token': 'synthetic-notification'})
    await service.dispatch('settings.update', {'patch': {'preferredVoice': 'gpt-realtime-2.1',
        'voiceName': 'sage', 'voiceInterruptions': False}})
    await service.dispatch('bundle.default', {'scope': 'shared', 'bundle': 'foundation'})
    await service.dispatch('session.create', {})
    row = service._session()
    service._message(row, 'user', 'Retained synthetic history')
    service._message(row, 'assistant', 'Retained synthetic answer')
    row.update(status='stopped', stopRequested=True)
    from amplifier_web.message_queue import enqueue
    enqueue(service, row, {'text': 'kept held input'}, 'synthetic-held-input', 'ui')
    row['queuedMessages']['status'] = 'held'
    service.state['settings']['updates'].update(autoCheck=False, autoInstall=False, channel='recommended')
    service._save_changes(sessions={row['id']}, globals={'settings'})
    # Named protected files are synthetic stored inputs, not a Task Scheduler
    # registration or an installed TLS/OS trust qualification.
    for name, content in [('config/retained-service.json', '{"owned":"service"}'),
                          ('config/tls/retained.pem', 'synthetic-tls-identity'),
                          ('sessions/' + row['id'] + '/configuration.json', '{"model":"retained"}')]:
        write_private(service.data_dir / name, content, owned_root=service.data_dir)
    workspace = Path(service.state['settings']['workspace'])
    store.update(workspace, 'project', lambda value: value.update(policies={'retained': True}))
    devices = served['terminal_setup'].devices
    grant, _ = devices.grant('synthetic enrolled device', uuid.uuid4().hex)
    enrolled = devices.redeem(grant)
    devices.grant('synthetic pending grant', uuid.uuid4().hex)
    served['device_pairing'].start('synthetic pending pairing', 'a' * 43)
    await service.smart_tools.configure({'id': 'owned', 'name': 'Owned test',
        'transport': 'streamable-http', 'url': 'https://example.invalid/mcp', 'auth': 'oauth'})
    tool = service.smart_tools._server('owned')
    credential = service.smart_tools.root / 'credentials' / (configuration_key(tool) + '.json')
    write_private(credential, '{"tokens":{"access_token":"synthetic-tool"}}',
                  owned_root=service.data_dir)
    with service.linked_instances.store.transaction() as state:
        state['links']['owned'] = {'direction': 'outgoing', 'revoked': False,
                                   'credential': 'synthetic-link', 'credentialDigest': 'synthetic-digest'}
        state['commands']['past'] = {'result': {'kept': True}}
    auth.write_sign_in_key(service.data_dir, (1, 'b' * 64))
    return {'device': enrolled, 'tool': credential,
            'workspace': store.path(workspace, 'project')}


def _combined_protected(service, paths):
    from amplifier_web import auth
    return {'sessions': copy.deepcopy(service.state['sessions']),
        'clients': copy.deepcopy(service.clients.records),
        'workspace': service.state['settings']['workspace'],
        'updates': copy.deepcopy(service.state['settings']['updates']),
        'identity': (auth.control_token(service.data_dir), auth.session_secret(service.data_dir),
                     auth.data_identity(service.data_dir)),
        'files': {str(path): path.read_bytes() for path in paths}}


def _combined_fact(record_property, **facts):
    record_property('combined_reset', json.dumps({'platform': os.name,
        'realAppFactory': True, 'ordinaryInstalledUserQualified': False,
        'warmWorkerQualified': False, 'powerCutQualified': False, **facts}, sort_keys=True))


def test_combined_reset_owner_snapshot_and_shared_home_admission(combined_home, record_property):
    from test_clean_start_reset import preview, apply, SOURCE

    async def exercise():
        async with _combined_service(combined_home) as (served, _client):
            service = served['service']
            await _combined_seed(served)
            before = reset._snapshot(service.management)
            refused = await preview(service, consent=False)
            assert not refused['allowed'] and refused['requiresSharedHomeConsent']
            assert 'confirmationToken' not in refused
            assert reset._snapshot(service.management) == before
            for source in ({**SOURCE, 'clientId': 'two'}, {**SOURCE, 'origin': 'agent'},
                           {**SOURCE, 'callerSessionId': service._session()['id']}):
                shown = await preview(service)
                with pytest.raises(reset.CleanStartUnchanged):
                    await apply(service, shown, source=source)
                assert reset._snapshot(service.management) == before
            shown = await preview(service)
            with pytest.raises(reset.CleanStartUnchanged):
                await apply(service, {**shown, 'sharedHome': False})
            # Real same-account replacement, not a mocked snapshot or os.name.
            from amplifier_web.deployment import write_private
            keys = service.management.settings.shared_home / 'keys.env'
            write_private(keys, keys.read_bytes() + b'RESET_LATER=retained\n',
                          owned_root=service.management.settings.shared_home)
            changed = reset._snapshot(service.management)
            with pytest.raises(reset.CleanStartUnchanged, match='changed'):
                await apply(service, shown)
            assert reset._snapshot(service.management) == changed
            assert not (service.data_dir / 'reset-recovery').exists()
            row = service._session()
            row['status'] = 'working'
            active = await preview(service)
            assert not active['allowed'] and 'active work' in active['message']
            row['status'] = 'stopped'
            async with service.update_manager.lock:
                assert not (await preview(service))['allowed']
            assert reset._snapshot(service.management) == changed
            assert service.runtime.sent == service.runtime.stopped == []
            _combined_fact(record_property, consent=True, owner=True, changedPreimage=True,
                           noParticipantEffects=True)
    asyncio.run(exercise())


def test_combined_reset_order_preservation_and_sqlite_reopen(combined_home, monkeypatch, record_property):
    import sqlite3
    from amplifier_web import auth
    from amplifier_web.reset_retention import Retention
    from amplifier_web.setup import SetupManager
    from test_clean_start_reset import preview, apply

    async def exercise():
        expected = {'preferredVoice': 'gpt-live-1', 'voiceName': 'marin',
                    'voiceInterruptions': True, 'bundle': 'work'}
        async with _combined_service(combined_home) as (served, _client):
            service = served['service']
            seeded = await _combined_seed(served)
            paths = [seeded['workspace'], service.data_dir / 'config/retained-service.json',
                service.data_dir / 'config/tls/retained.pem',
                service.data_dir / 'sessions' / service._session()['id'] / 'configuration.json']
            before = _combined_protected(service, paths)
            shown = await preview(service)
            events = []
            with monkeypatch.context() as patch:
                def observe(owner, name, label):
                    original = getattr(owner, name)
                    def call(*args, **kwargs):
                        events.append(label)
                        return original(*args, **kwargs)
                    patch.setattr(owner, name, call)
                for owner, name, label in [
                    (SetupManager, 'clean_start', 'setup'),
                    (service.management.notifications, 'clean_start', 'notifications'),
                    (service.smart_tools, 'clean_start', 'tools'),
                    (service.linked_instances, 'clean_start', 'links'),
                    (served['terminal_setup'].devices, 'clean_start', 'devices'),
                    (auth, 'clean_start', 'auth'), (service, 'clear_reset_access', 'transient'),
                    (service, '_reset_preference_records', 'sqlite')]:
                    observe(owner, name, label)
                original_effect, original_success = Retention.clean_start_effect, Retention.succeed
                def effect(owner, operation, state):
                    events.append(state)
                    return original_effect(owner, operation, state)
                def succeed(owner, operation):
                    # Separate SQLite connection reads the committed result and
                    # default projection before journal success or later refresh.
                    with closing(sqlite3.connect(service.data_dir / 'app.sqlite3')) as db:
                        values = {key: json.loads(db.execute(
                            "SELECT value FROM state_records WHERE kind='global' AND id=?", (key,)
                            ).fetchone()[0])['value'] for key in ('settings', 'maintenance')}
                    assert {key: values['settings'][key] for key in expected} == expected
                    assert values['maintenance']['phase'] == 'ready'
                    assert values['maintenance']['operationId'] == operation == shown['operationId']
                    assert owner.state['operations'][operation]['cleanStartEffect'] == 'committed'
                    events.append('success')
                    return original_success(owner, operation)
                patch.setattr(Retention, 'clean_start_effect', effect)
                patch.setattr(Retention, 'succeed', succeed)
                assert await apply(service, shown) is True
            assert events == ['started', 'setup', 'notifications', 'tools', 'links', 'devices',
                              'auth', 'transient', 'sqlite', 'committed', 'success']
            assert _combined_protected(service, paths) == before
            store = service.management.settings
            assert store.read(service.data_dir) == {'config': {'keep': True},
                'unknownSetting': {'retained': True}, 'module_sources': {'keep': 'retained-source'},
                'voice': {}, 'bundle': {}}
            assert (store.shared_home / 'keys.env').read_bytes() == b''
            assert 'RESET_COMBINED_KEY' not in os.environ
            assert os.environ['RESET_COMBINED_EXTERNAL'] == 'external-override'
            assert not service.management.notifications.read()['enabled']
            assert service.management.notifications.read()['token'] == ''
            assert not seeded['tool'].exists() and service.smart_tools.state['servers'] == []
            assert served['terminal_setup'].devices.identify(seeded['device']['token']) is None
            assert served['terminal_setup'].devices.read() == {'grants': {}, 'devices': {}}
            assert served['device_pairing'].pending == {}
            assert auth.read_sign_in_key(service.data_dir) is None
            with service.linked_instances.store.transaction() as links:
                assert links['links']['owned']['revoked'] and 'credential' not in links['links']['owned']
                assert links['commands']['past']['result'] == {'kept': True}
            import tarfile
            with tarfile.open(service.data_dir / 'backups' / shown['operationId'] / 'private-state.tar.gz') as archive:
                assert archive.getnames() == ['clean-start.json']
                content = archive.extractfile('clean-start.json').read()
                assert json.loads(content)['credentialPreimagesRetained'] is False
                assert b'synthetic-secret' not in content and b'synthetic-tool' not in content
            assert service.runtime.sent == service.runtime.stopped == []
        async with _combined_service(combined_home) as (reopened, _client):
            service = reopened['service']
            reloaded = _combined_protected(service, paths)
            # Reopening reattaches both clients, which restarts their clocks.
            kept, saved = ({**{key: value for key, value in snapshot.items() if key != 'sessions'},
                            'clients': without_activity_clocks(snapshot['clients'])}
                           for snapshot in (reloaded, before))
            assert kept == saved
            # Startup re-observes transient execution/host fields. Full rows
            # above were exact across Reset; these saved conversation/control
            # fields must also survive the real close/reopen unchanged.
            fields = ('id', 'title', 'workspace', 'bundle', 'messages', 'status', 'stopRequested',
                      'queuedMessages', '_queuedMessageInputs', 'configuration', 'selection')
            assert [{key: row.get(key) for key in fields} for row in reloaded['sessions']] == [
                {key: row.get(key) for key in fields} for row in before['sessions']]
            assert {key: service.get_state()['settings'][key] for key in expected} == expected
            assert reset.observation(service.data_dir, shown['operationId'], shown['confirmationToken'], 'one')['phase'] == 'ready'
            await service.dispatch('session.create', {})
            assert service._session()['bundle'] == 'work'
            _combined_fact(record_property, orderedParticipants=events, durableDefaults=True,
                           reopenedResult=True, preserved=True, noRuntimeReplay=True)
    asyncio.run(exercise())


def test_combined_reset_result_after_signout(combined_home, record_property):
    from amplifier_web import auth, browser_entry
    from test_clean_start_reset import preview, apply

    async def exercise():
        async with _combined_service(combined_home) as (served, client):
            service = served['service']
            await _combined_seed(served)
            cookie = {'Cookie': 'amplifier_unified_session=' + auth.new_session(served['session_secret'])}
            assert (await client.get('/api/state', headers=cookie)).status == 200
            grants = served['browser_entry']
            if os.name == 'nt':
                assert grants is not None  # Real native initialization must have succeeded.
            binding = browser_entry.Binding(service.update_manager.running_identity['instanceId'],
                auth.data_identity(service.data_dir), str(client.make_url('/')).rstrip('/'), 'synthetic-owner')
            ticket = grants.issue(binding) if grants is not None else None
            shown = await preview(service)
            await apply(service, shown)
            assert (await client.get('/api/state', headers=cookie)).status == 401
            if grants is not None:
                assert grants.consume(ticket, binding) is None
            assert served['device_pairing'].pending == {}
            before = copy.deepcopy(service.clients.records)
            headers = {'X-Amplifier-Client': 'one', 'X-Amplifier-Reset-Token': shown['confirmationToken']}
            path = reset.RESULT_PATH + shown['operationId']
            response = await client.get(path, headers=headers)
            assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
            assert not response.cookies
            assert await response.json() == {'operationId': shown['operationId'],
                                             'scope': 'cleanStart', 'phase': 'ready'}
            for changed in ({}, {**headers, 'X-Amplifier-Reset-Token': '0' * 32},
                            {**headers, 'X-Amplifier-Client': 'two'}):
                assert (await client.get(path, headers=changed)).status == 404
            assert (await client.get(path, headers={**headers, 'Origin': 'https://other.invalid'})).status == 403
            assert (await client.post(path, headers=headers)).status in {401, 403}
            assert (await client.get('/api/state', headers=headers)).status == 401
            assert service.clients.records == before
            _combined_fact(record_property, signedOut=True, pendingGrantsCleared=True,
                           resultOnly=True, noNewAuthority=True)
    asyncio.run(exercise())


@pytest.mark.parametrize('mode', ['participant', 'sqlite-before', 'sqlite-after', 'journal'])
def test_combined_reset_partial_and_completion_outcomes(combined_home, monkeypatch, record_property, mode):
    from amplifier_web.reset_retention import Retention
    from test_clean_start_reset import preview, apply

    async def exercise():
        async with _combined_service(combined_home) as (served, _client):
            service = served['service']
            seeded = await _combined_seed(served)
            before = _combined_protected(service, [seeded['workspace']])
            shown = await preview(service)
            calls = []
            with monkeypatch.context() as patch:
                if mode == 'participant':
                    original = service.management.notifications.clean_start
                    def fail(expected):
                        original(expected)
                        calls.append(mode)
                        raise OSError('synthetic failure after real notification effect')
                    patch.setattr(service.management.notifications, 'clean_start', fail)
                elif mode.startswith('sqlite-'):
                    original = service._publish_changes
                    def fail(*args, **kwargs):
                        if (not calls and service.state.get('maintenance', {}).get('scope') == 'cleanStart'
                                and service.state['maintenance'].get('phase') == 'ready'):
                            if mode == 'sqlite-after':
                                original(*args, **kwargs)
                            calls.append(mode)
                            raise OSError('synthetic SQLite publication failure')
                        return original(*args, **kwargs)
                    patch.setattr(service, '_publish_changes', fail)
                else:
                    def fail(owner, operation):
                        assert owner.state['operations'][operation]['cleanStartEffect'] == 'committed'
                        calls.append(mode)
                        raise OSError('synthetic final journal failure')
                    patch.setattr(Retention, 'succeed', fail)
                if mode == 'sqlite-after':
                    assert await apply(service, shown) is True
                else:
                    with pytest.raises(ValueError, match='saved outcome'):
                        await apply(service, shown)
            outcome = reset.observation(service.data_dir, shown['operationId'], shown['confirmationToken'], 'one')
            assert outcome['phase'] == ('ready' if mode == 'sqlite-after' else 'unknown')
            assert calls == [mode]
            assert _combined_protected(service, [seeded['workspace']]) == before
            assert (service.management.settings.shared_home / 'keys.env').read_bytes() == b''
            original_row = copy.deepcopy(Retention(service.data_dir).load()['operations'][shown['operationId']])
            if mode != 'sqlite-after':
                with pytest.raises(reset.CleanStartUnchanged, match='unverified'):
                    await apply(service, await preview(service))
                assert Retention(service.data_dir).load()['operations'][shown['operationId']] == original_row
            else:
                with pytest.raises(reset.CleanStartUnchanged):
                    await apply(service, shown)
            assert calls == [mode] and service.runtime.sent == service.runtime.stopped == []
            _combined_fact(record_property, phase=mode, outcome=outcome['phase'],
                           originalPreserved=True, noReplay=True)
    asyncio.run(exercise())


@contextmanager
def _participant_lock_witness(home, owner, lock_path, options, monkeypatch, record_property,
                              *, after_acquire=lambda: None):
    """Observe the real participant lease and leave all mutation to its owner."""
    from amplifier_web.deployment import write_private
    write_private(lock_path, 'synthetic participant lock', owned_root=home)
    before = reset.private_snapshot(lock_path, home)
    observed = []

    @contextmanager
    def locked(path, **actual):
        assert Path(path) == lock_path and actual == options
        with FileLock(path, **actual) as lock:
            assert lock.is_locked
            contender = subprocess.run([sys.executable, '-I', '-B', '-c',
                'import sys; from filelock import FileLock, Timeout\n'
                'try:\n with FileLock(sys.argv[1], timeout=0, preserve_lock_file=True): pass\n'
                'except Timeout: sys.exit(9)\n', str(lock_path)], capture_output=True, timeout=10,
                **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}))
            assert contender.returncode == 9, {'returncode': contender.returncode,
                'stdoutBytes': len(contender.stdout), 'stderrBytes': len(contender.stderr)}
            observed.append(True)
            after_acquire()
            yield lock

    with monkeypatch.context() as patch:
        patch.setattr(owner, 'FileLock', locked)
        yield
    assert observed == [True]
    if os.name == 'nt':
        assert reset.private_snapshot(lock_path, home) == before
        record_property('native_reset_participant_lock', json.dumps({
            'owner': owner.__name__, 'sameIdentityAndAcl': True, 'sameContent': True,
            'contenderReturncode': 9, 'sameAccountProcess': True, 'newUserLogon': False}, sort_keys=True))


@pytest.mark.parametrize('changed', [False, True])
def test_keys_participant_clears_only_current_private_copy_inside_stable_lock(
        participant_home, changed, monkeypatch, record_property):
    from amplifier_web import setup
    from amplifier_web.host import config
    from amplifier_web.deployment import write_private
    from amplifier_web.preferences import SettingsStore
    home = participant_home
    manager = setup.SetupManager(home, store=SettingsStore(home, shared_home=home))
    keys = home / 'keys.env'
    old = 'RESET_PARTICIPANT_KEY=synthetic-private\nRESET_PARTICIPANT_EXTERNAL=saved-value\n'
    current = old + 'RESET_PARTICIPANT_LATER=new-private-value\n'
    write_private(keys, old, owned_root=home)
    monkeypatch.setattr(config, '_KEY_FILE_VALUES', {})
    monkeypatch.delenv('RESET_PARTICIPANT_KEY', raising=False)
    monkeypatch.delenv('RESET_PARTICIPANT_LATER', raising=False)
    monkeypatch.setenv('RESET_PARTICIPANT_EXTERNAL', 'explicit-external-value')
    config._load_keys(keys)
    assert os.environ['RESET_PARTICIPANT_KEY'] == 'synthetic-private'
    assert os.environ['RESET_PARTICIPANT_EXTERNAL'] == 'explicit-external-value'
    before = manager.clean_start_snapshot()
    mutated = []

    def change():
        if changed:
            write_private(keys, current, owned_root=home)
            mutated.append(manager.clean_start_snapshot())

    options = {'timeout': 0, **({'preserve_lock_file': True} if os.name == 'nt' else {})}
    with _participant_lock_witness(home, setup, home / 'keys.env.lock', options,
                                  monkeypatch, record_property, after_acquire=change):
        if changed:
            with pytest.raises(ValueError, match='changed'):
                manager.clean_start(before)
        else:
            manager.clean_start(before)
    if changed:
        assert manager.clean_start_snapshot() == mutated[0]
        assert keys.read_bytes() == current.encode()
        assert os.environ['RESET_PARTICIPANT_KEY'] == 'synthetic-private'
    else:
        assert keys.read_bytes() == b''
        assert 'RESET_PARTICIPANT_KEY' not in os.environ
    assert os.environ['RESET_PARTICIPANT_EXTERNAL'] == 'explicit-external-value'
    assert not (home / 'reset-recovery').exists()


@pytest.mark.parametrize('changed', [False, True])
def test_devices_participant_revokes_current_grants_and_credentials_inside_stable_lock(
        participant_home, changed, monkeypatch, record_property):
    from amplifier_web.deployment import write_private
    home = participant_home
    devices = terminal_devices.TerminalDevices(home)
    grant, _ = devices.grant('synthetic device', uuid.uuid4().hex)
    credential = devices.redeem(grant)
    pending_id = uuid.uuid4().hex
    devices.grant('synthetic pending', pending_id)
    assert devices.identify(credential['token']) == credential['id']
    assert pending_id in devices.read()['grants']
    before = devices.clean_start_snapshot()
    current = devices.read()
    current['unrelated'] = {'retained': True}
    mutated = []

    def change():
        if changed:
            write_private(devices.path, json.dumps(current), owned_root=home)
            mutated.append(devices.clean_start_snapshot())

    options = {'preserve_lock_file': True} if os.name == 'nt' else {}
    with _participant_lock_witness(home, terminal_devices, devices.path.with_name(devices.path.name + '.lock'),
                                  options, monkeypatch, record_property, after_acquire=change):
        if changed:
            with pytest.raises(ValueError, match='changed'):
                devices.clean_start(before)
        else:
            devices.clean_start(before)
    if changed:
        assert devices.clean_start_snapshot() == mutated[0]
        assert devices.read() == current
        assert devices.identify(credential['token']) == credential['id']
    else:
        assert devices.read() == {'grants': {}, 'devices': {}}
        assert devices.identify(credential['token']) is None
    assert not (home / 'reset-recovery').exists()


@pytest.mark.parametrize('changed', [False, True])
def test_access_participant_signs_out_without_replacing_installation_identity(participant_home, changed):
    from amplifier_web import auth
    home = participant_home
    identity = (auth.control_token(home), auth.session_secret(home), auth.data_identity(home))
    auth.write_sign_in_key(home, (1, 'a' * 64))
    auth._write_epoch(home, 1)
    before = auth.clean_start_snapshot(home)
    if changed:
        auth.write_sign_in_key(home, (2, 'b' * 64))
        current = auth.clean_start_snapshot(home)
        with pytest.raises(ValueError, match='Local access changed'):
            auth.clean_start(home, before)
        assert auth.clean_start_snapshot(home) == current
    else:
        auth.clean_start(home, before)
        assert auth.read_sign_in_key(home) is None
        assert auth.sign_in_key_bytes(home) == auth._NO_SIGN_IN_KEY
        assert auth._read_epoch(home) > 1
        after = auth.clean_start_snapshot(home)
        assert after['key']['identity'] != before['key']['identity']
        assert after['epoch']['identity'] != before['epoch']['identity']
    assert identity == (auth.control_token(home), auth.session_secret(home), auth.data_identity(home))
    # This direct participant test does not commit a Reset ledger or prove
    # namespace persistence. Combined service admission is qualified separately.
    assert not (home / 'reset-recovery').exists()


@pytest.mark.parametrize('changed', [False, True])
def test_links_participant_revokes_access_but_keeps_original_results(
        participant_home, changed, monkeypatch, record_property):
    links = linked_instances.LinkedInstances(participant_home,
        {'public_origins': [], 'linked_instances': False, 'tls': {}})
    lock_path = links.store.path.with_suffix('.lock')
    with _observed_link_transaction(links.store, monkeypatch, record_property) as state:
        state['links']['one'] = {'revoked': False, 'credential': 'synthetic-private',
                                'credentialDigest': 'synthetic-digest', 'direction': 'outgoing'}
        state['commands']['one'] = {'offer': {'secret': 'synthetic-offer', 'scope': 'link'},
                                   'expiresAt': 123, 'result': {'completed': True}}
        state['unrelated'] = {'retained': True}
        original = copy.deepcopy(state)
        if os.name == 'nt':
            with windows_files.directory(lock_path.parent, owned_root=participant_home) as pinned:
                lock_identity = pinned.file_identity(lock_path.name)
            contender = subprocess.run([sys.executable, '-I', '-B', '-c',
                'import sys; from filelock import FileLock, Timeout\n'
                'try:\n with FileLock(sys.argv[1], timeout=0, preserve_lock_file=True): pass\n'
                'except Timeout: sys.exit(9)\n', str(lock_path)], capture_output=True, timeout=10,
                creationflags=subprocess.CREATE_NO_WINDOW)
            assert contender.returncode == 9, {'returncode': contender.returncode,
                'stdoutBytes': len(contender.stdout), 'stderrBytes': len(contender.stderr)}
    if os.name == 'nt':
        with windows_files.directory(lock_path.parent, owned_root=participant_home) as pinned:
            assert pinned.file_identity(lock_path.name) == lock_identity
            lock_content = pinned.read_private(lock_path.name, limit=1024)
    before = links.clean_start_snapshot()
    if changed:
        with links.store.transaction() as state:
            state['commands']['later'] = {'result': {'completed': True}}
        current = links.clean_start_snapshot()
        with pytest.raises(ValueError, match='Installation links changed'):
            links.clean_start(before)
        assert links.clean_start_snapshot() == current
    else:
        links.clean_start(before)
        expected = copy.deepcopy(original)
        expected['links']['one'] = {'revoked': True, 'direction': 'outgoing'}
        expected['commands']['one'].update(offer={'scope': 'link'}, expiresAt=0, resetRevoked=True)
        with links.store.transaction() as state:
            assert state == expected
        assert links.clean_start_snapshot()['content'] is not None
    if os.name == 'nt':
        with windows_files.directory(lock_path.parent, owned_root=participant_home) as pinned:
            assert pinned.file_identity(lock_path.name) == lock_identity
            assert pinned.read_private(lock_path.name, limit=1024) == lock_content
        record_property('native_reset_link_lock', json.dumps({
            'sameIdentityAndAcl': True, 'sameContent': True, 'contenderReturncode': 9,
            'sameAccountProcess': True, 'newUserLogon': False}, sort_keys=True))
    assert not (participant_home / 'reset-recovery').exists()


def _closed_exception(error):
    """Keep codes and source locations, never messages, paths, args or locals."""
    owners = {
        'amplifier_web.linked_instances', 'amplifier_web.deployment',
        'amplifier_web.windows_files', 'amplifier_web.windows_removal',
        'amplifier_web.reset_retention', 'amplifier_web.application_retention',
        'filelock._api', 'filelock._windows', 'subprocess',
    }
    rows, seen = [], set()
    while error is not None and id(error) not in seen and len(rows) < 4:
        seen.add(id(error))
        row = {'type': type(error).__name__[:80]}
        for name in ('errno', 'winerror', 'native_status', 'returncode'):
            value = getattr(error, name, None)
            if type(value) is int and -(2**63) <= value < 2**63:
                row[name] = value
        frames, trace = [], error.__traceback__
        while trace is not None:
            owner = trace.tb_frame.f_globals.get('__name__')
            if owner in owners:
                frames.append({'owner': owner, 'line': trace.tb_lineno})
            trace = trace.tb_next
        row['frames'] = frames[-8:]
        rows.append(row)
        # `raise ... from None` hides context in pytest output but preserves it
        # here. Observe it without changing the original exception or cause.
        error = error.__cause__ if error.__cause__ is not None else error.__context__
    return rows


@contextmanager
def _observed_link_transaction(store, monkeypatch, record_property):
    report = {'filelock': metadata.version('filelock'),
              'publicationEntered': False, 'publicationReturned': False}
    publish = linked_instances.write_private
    def observed(*args, **kwargs):
        report['publicationEntered'] = True
        result = publish(*args, **kwargs)
        report['publicationReturned'] = True
        return result
    try:
        with monkeypatch.context() as patch:
            patch.setattr(linked_instances, 'write_private', observed)
            with store.transaction() as state:
                yield state
    except Exception as error:
        report['failure'] = _closed_exception(error)
        raise
    finally:
        record_property('native_reset_link_transaction', json.dumps(report, sort_keys=True))
        print('native_reset_link_transaction=' + json.dumps(report, sort_keys=True))


def _retention_error_summary(report, state):
    def fingerprints(errors):
        return [{'bytes': len(value.encode('utf-8')),
                 'sha256': hashlib.sha256(value.encode('utf-8')).hexdigest()}
                for value in errors[:8]]
    errors = report['errors']
    rows = [row.get('errors', []) for row in state['operations'].values() if row.get('errors')]
    return {'cleanupComplete': report['cleanupComplete'], 'errorCount': len(errors),
            'errors': fingerprints(errors), 'rowErrorCounts': [len(row) for row in rows],
            'rowErrors': [fingerprints(row) for row in rows],
            'reportMatchesRows': errors == [error for row in rows for error in row]}


def _observed_retention_call(report, stage, call):
    def observed(*args, **kwargs):
        try:
            return call(*args, **kwargs)
        except Exception as error:
            report.setdefault('boundaryFailures', []).append(
                {'stage': stage, 'exceptions': _closed_exception(error)})
            raise
    return observed


@pytest.mark.parametrize('boundary', ['publication', 'lock-exit'])
def test_link_failure_diagnostic_preserves_suppressed_cause_and_publication_outcome(
        participant_home, monkeypatch, boundary, capsys):
    error = PermissionError(13, 'synthetic secret at C:/private/account/credential')
    error.winerror = 32
    store, records = linked_instances.LinkStore(participant_home), []
    if boundary == 'publication':
        def refuse(*args, **kwargs):
            raise error
        monkeypatch.setattr(linked_instances, 'write_private', refuse)
    else:
        real_lock = linked_instances.FileLock
        @contextmanager
        def lock(*args, **kwargs):
            with real_lock(*args, **kwargs):
                yield
            raise error
        monkeypatch.setattr(linked_instances, 'FileLock', lock)
    with pytest.raises(linked_instances.AppError) as failure:
        with _observed_link_transaction(store, monkeypatch,
                lambda name, value: records.append((name, value))) as state:
            state['unrelated'] = {'kept': True}
    assert failure.value.code == 'link_store_unavailable'
    assert failure.value.__context__ is error and failure.value.__suppress_context__
    assert len(records) == 1 and records[0][0] == 'native_reset_link_transaction'
    report = json.loads(records[0][1])
    assert report['publicationEntered']
    assert report['publicationReturned'] == (boundary == 'lock-exit')
    assert report['failure'][0]['type'] == 'AppError'
    assert report['failure'][1]['type'] == 'PermissionError'
    assert report['failure'][1]['errno'] == 13 and report['failure'][1]['winerror'] == 32
    assert report['failure'][0]['frames'][-1]['owner'] == 'amplifier_web.linked_instances'
    for output in (records[0][1], capsys.readouterr().out):
        assert 'synthetic secret' not in output and 'C:/private' not in output


def test_retention_error_diagnostic_preserves_report_row_equality_without_text():
    errors = ['owned-operation: synthetic private C:/private/path --credential=secret'] * 10
    report = {'cleanupComplete': False, 'errors': errors}
    state = {'operations': {'owned': {'errors': list(errors)}}}
    result = _retention_error_summary(report, state)
    assert result['errorCount'] == 10 and result['rowErrorCounts'] == [10]
    assert len(result['errors']) == len(result['rowErrors'][0]) == 8
    assert result['reportMatchesRows'] and not result['cleanupComplete']
    assert result['errors'][0] == {
        'bytes': len(errors[0].encode()), 'sha256': hashlib.sha256(errors[0].encode()).hexdigest()}
    assert 'private/path' not in json.dumps(result) and 'credential' not in json.dumps(result)
    state['operations']['owned']['errors'].pop()
    assert not _retention_error_summary(report, state)['reportMatchesRows']


def test_retention_boundary_diagnostic_preserves_real_failure_and_bounds_context():
    error = OSError(13, 'private path and secret')
    error.winerror = 5
    error.native_status = -1073741790
    error.returncode = 'private-value-is-not-a-code'
    error.__context__ = error
    calls, report = [], {}
    def refuse(*args, **kwargs):
        calls.append((args, kwargs))
        raise error
    observed = _observed_retention_call(report, 'remove-member', refuse)
    with pytest.raises(OSError) as caught:
        observed('owned input', expected='identity')
    assert caught.value is error and calls == [(('owned input',), {'expected': 'identity'})]
    assert report == {'boundaryFailures': [{'stage': 'remove-member', 'exceptions': [{
        'type': 'PermissionError', 'errno': 13, 'winerror': 5,
        'native_status': -1073741790, 'frames': []}]}]}
    previous = error
    for _ in range(8):
        current = ValueError('private')
        current.__context__, previous = previous, current
    assert len(_closed_exception(previous)) == 4


@pytest.mark.parametrize('changed', [False, True])
def test_tools_participant_forgets_only_selected_inactive_oauth_copies(participant_home, changed):
    import sqlite3
    from amplifier_web.deployment import write_private
    from amplifier_web.smart_tools import SmartToolsManager, configuration_key
    home = participant_home
    row = {'id': 'one', 'transport': 'http', 'url': 'https://example.invalid/mcp', 'auth': 'oauth'}
    credential = home / 'smart-tools' / 'credentials' / (configuration_key(row) + '.json')
    unrelated = credential.with_name('unselected.json')
    write_private(credential, '{"tokens":{"access_token":"synthetic"}}', owned_root=home)
    write_private(unrelated, '{"retained":true}', owned_root=home)
    retained = reset.private_snapshot(unrelated, home)
    with closing(sqlite3.connect(':memory:')) as database:
        service = SimpleNamespace(data_dir=home, db=database, lock=asyncio.Lock(), state={})
        manager = SmartToolsManager(service)
        manager.state['servers'] = [row]
        manager.state['installations'] = [{'id': 'installed', 'retained': True}]
        manager.schemas['one'] = {'synthetic': True}
        result = json.dumps({'status': 'completed', 'result': {'retained': True}})
        database.execute('INSERT INTO smart_tool_operations VALUES (?, ?)', ('original-result', result))
        before = manager.clean_start_snapshot()
        if changed:
            write_private(credential, '{"tokens":{"access_token":"new-synthetic"}}', owned_root=home)
            current = manager.clean_start_snapshot()
            with pytest.raises(ValueError, match='Tool connections changed'):
                manager.clean_start(before)
            assert manager.clean_start_snapshot() == current
            assert manager.schemas == {'one': {'synthetic': True}}
        else:
            manager.clean_start(before)
            assert not credential.exists() and not manager.state['servers'] and not manager.schemas
        assert manager.state['installations'] == [{'id': 'installed', 'retained': True}]
        assert database.execute('SELECT value FROM smart_tool_operations WHERE id=?',
                                ('original-result',)).fetchone() == (result,)
        assert reset.private_snapshot(unrelated, home) == retained
        assert not manager.connections and not manager.oauth.sessions
    assert not (home / 'reset-recovery').exists()


# These are discriminators, not a durable-storage implementation. In particular,
# a successful native flush/reopen is not a simulated power cut or permission to
# remove the Windows Reset guards. MS-FSA 2.1.5.7 and product note 80 describe
# NTFS directory persistence; the local user-mode invocation is measured here.
@contextmanager
def _ordinary_token(api):
    """Same account, medium integrity, administrator deny-only; no enabling.

    Unlike token_user_default_owner (which changes an elevated process token),
    this only changes the newly restricted token's default owner. File creation
    uses that effective thread token; the process token is never modified.
    """
    H, D, P, B = windows_files.HANDLE, windows_files.DWORD, windows_files.PVOID, windows_files.BOOL
    security = C.WinDLL('advapi32', use_last_error=True)
    kernel = C.WinDLL('kernel32', use_last_error=True)
    class SidAttributes(C.Structure):
        _fields_ = [('sid', P), ('attributes', D)]
    class Luid(C.Structure):
        _fields_ = [('low', D), ('high', C.c_int32)]
    class Privilege(C.Structure):
        _fields_ = [('luid', Luid), ('attributes', D)]
    signatures = {
        'CreateRestrictedToken': (B, [H, D, D, C.POINTER(SidAttributes), D, P, D, P, C.POINTER(H)]),
        'SetTokenInformation': (B, [H, C.c_int32, P, D]),
        'ConvertStringSidToSidW': (B, [C.c_wchar_p, C.POINTER(P)]),
        'GetLengthSid': (D, [P]),
        'ImpersonateLoggedOnUser': (B, [H]), 'RevertToSelf': (B, []),
        'OpenThreadToken': (B, [H, D, B, C.POINTER(H)]),
        'CheckTokenMembership': (B, [H, P, C.POINTER(B)]),
        'LookupPrivilegeValueW': (B, [C.c_wchar_p, C.c_wchar_p, C.POINTER(Luid)]),
    }
    for name, (result, args) in signatures.items():
        function = getattr(security, name)
        function.restype, function.argtypes = result, args
    kernel.GetCurrentThread.restype, kernel.GetCurrentThread.argtypes = H, []
    primary, restricted, effective, existing, administrators, medium = H(), H(), H(), H(), P(), P()
    impersonating = False
    def info(token, kind):
        size = D()
        assert not api.GetTokenInformation(token, kind, None, 0, C.byref(size))
        assert C.get_last_error() == 122 and 0 < size.value <= 65536
        data = C.create_string_buffer(size.value)
        api.ok(api.GetTokenInformation(token, kind, data, size, C.byref(size)))
        return data
    try:
        if security.OpenThreadToken(kernel.GetCurrentThread(), 8, True, C.byref(existing)):
            raise AssertionError('The discriminator must not replace an existing thread token')
        assert C.get_last_error() == 1008  # ERROR_NO_TOKEN
        api.ok(api.OpenProcessToken(api.GetCurrentProcess(), 0x8A, C.byref(primary)))
        api.ok(security.ConvertStringSidToSidW('S-1-5-32-544', C.byref(administrators)))
        disabled = SidAttributes(administrators, 0)
        api.ok(security.CreateRestrictedToken(primary, 1, 1, C.byref(disabled),
                                              0, None, 0, None, C.byref(restricted)))
        user = info(restricted, 1)
        owner = P(C.cast(user, C.POINTER(P))[0])
        api.ok(security.SetTokenInformation(restricted, 4, C.byref(owner), C.sizeof(owner)))
        api.ok(security.ConvertStringSidToSidW('S-1-16-8192', C.byref(medium)))
        label = SidAttributes(medium, 0x20)  # SE_GROUP_INTEGRITY, medium (never raise a token).
        original_label = info(restricted, 25)
        assert int(api.sid_text(C.cast(original_label, C.POINTER(P))[0]).split('-')[-1]) >= 8192
        api.ok(security.SetTokenInformation(restricted, 25, C.byref(label),
                                            C.sizeof(label) + security.GetLengthSid(medium)))
        api.ok(security.ImpersonateLoggedOnUser(restricted))
        impersonating = True
        api.ok(security.OpenThreadToken(kernel.GetCurrentThread(), 8, True, C.byref(effective)))
        effective_user, effective_owner = info(effective, 1), info(effective, 4)
        assert api.sid_text(C.cast(effective_user, C.POINTER(P))[0]) == api.sid
        assert api.sid_text(C.cast(effective_owner, C.POINTER(P))[0]) == api.sid
        integrity = info(effective, 25)
        assert api.sid_text(C.cast(integrity, C.POINTER(P))[0]) == 'S-1-16-8192'
        is_admin = B()
        api.ok(security.CheckTokenMembership(None, administrators, C.byref(is_admin)))
        assert not is_admin.value
        traverse = Luid()
        api.ok(security.LookupPrivilegeValueW(None, 'SeChangeNotifyPrivilege', C.byref(traverse)))
        privileges = info(effective, 3)
        count = C.cast(privileges, C.POINTER(D))[0]
        assert 4 + count * C.sizeof(Privilege) <= len(privileges)
        enabled = []
        for index in range(count):
            item = Privilege.from_buffer(privileges, 4 + index * C.sizeof(Privilege))
            if item.attributes & 2:
                assert (item.luid.low, item.luid.high) == (traverse.low, traverse.high)
                enabled.append('SeChangeNotifyPrivilege')
        yield {'sameTokenUser': api.sid, 'defaultOwnerIsTokenUser': True,
               'administratorMember': False, 'integritySid': 'S-1-16-8192',
               'enabledPrivileges': enabled, 'scope': 'restricted thread, not a new user logon',
               'privilegesEnabledByFixture': [], 'processTokenChanged': False}
    finally:
        if impersonating:
            api.ok(security.RevertToSelf())
        for handle in (existing, effective, restricted, primary):
            if handle:
                api.close(handle)
        if administrators:
            api.LocalFree(administrators)
        if medium:
            api.LocalFree(medium)


@pytest.fixture
def native_discriminator(record_property):
    if os.name != 'nt':
        pytest.skip('requires actual Windows NTFS and a restricted current-account token')
    assert sys.implementation.name == 'cpython' and sys.version_info[:2] == (3, 13)
    api = windows_files._API()
    root = windows_files.address(Path.home() / ('.unified-reset-discriminator-' + uuid.uuid4().hex))
    report = {'powerCutQualified': False, 'ordinaryInstalledResetQualified': False, 'cleanup': 'not-attempted',
              'python': sys.version, 'windows': tuple(sys.getwindowsversion())}
    try:
        with _ordinary_token(api) as token:
            report['token'] = token
            with windows_files.directory(root, owned_root=root, create=True) as pinned:
                report['rootIdentity'] = pinned.identity()[-1][1]
                report['filesystem'] = 'local-fixed-NTFS'
            try:
                yield SimpleNamespace(root=root, api=api, report=report)
            finally:
                with windows_files.directory(root, owned_root=root) as pinned:
                    assert pinned.identity()[-1][1] == report['rootIdentity']
                shutil.rmtree(root)
                report['cleanup'] = 'owned-root-removed'
    except BaseException as error:
        report['failure'] = {'type': type(error).__name__,
                             'winerror': getattr(error, 'winerror', None)}
        raise
    finally:
        record_property('native_reset_discriminator', json.dumps(report, sort_keys=True))
        print('native_reset_discriminator=' + json.dumps(report, sort_keys=True))


@contextmanager
def _flush_directory(case, path, *, writable=True, delete=False):
    # BACKUP_SEMANTICS opens directories; it enables no backup/restore privilege.
    access = 0x20080 | (0x40000000 if writable else 0) | (0x10000 if delete else 0)
    handle = case.api.CreateFileW(str(path), access, 3, None, 3, 0x02200000, None)
    if handle == windows_files._INVALID:
        raise C.WinError(C.get_last_error())
    try:
        identity = windows_files._identity(case.api.info(handle, path, directory=True))
        acl = case.api.validate_acl(handle, private=True)
        assert identity[0] == case.report['rootIdentity'][0]
        case.report.setdefault('directoryHandles', []).append({
            'role': 'root' if path == case.root else 'child', 'identity': identity,
            'access': f'{access:08x}', 'share': 3, 'flags': '02200000',
            'aclSha256': hashlib.sha256(json.dumps(acl).encode()).hexdigest()})
        yield handle, identity
        if not delete:  # A successful disposition may already unname this handle.
            assert windows_files._identity(case.api.info(handle, path, directory=True)) == identity
    finally:
        case.api.close(handle)


def _hosted_token_state(api):
    """Read actual token facts; neither impersonate nor enable privileges."""
    security = C.WinDLL('advapi32', use_last_error=True)
    kernel = C.WinDLL('kernel32', use_last_error=True)
    kernel.GetCurrentThread.restype = windows_files.HANDLE
    security.OpenThreadToken.argtypes = [windows_files.HANDLE, windows_files.DWORD,
                                        windows_files.BOOL, C.POINTER(windows_files.HANDLE)]
    security.OpenThreadToken.restype = windows_files.BOOL
    thread = windows_files.HANDLE()
    if security.OpenThreadToken(kernel.GetCurrentThread(), 8, True, C.byref(thread)):
        api.close(thread)
        raise AssertionError('Retention subprocess integration must not impersonate a thread token')
    assert C.get_last_error() == 1008  # ERROR_NO_TOKEN, not an inaccessible token.
    process = windows_files.HANDLE()
    api.ok(api.OpenProcessToken(api.GetCurrentProcess(), 8, C.byref(process)))
    try:
        def info(kind):
            size = windows_files.DWORD()
            api.GetTokenInformation(process, kind, None, 0, C.byref(size))
            value = C.create_string_buffer(size.value)
            api.ok(api.GetTokenInformation(process, kind, value, size, C.byref(size)))
            return value
        user, owner, integrity, elevation, privileges = (info(kind) for kind in (1, 4, 25, 20, 3))
        return {'user': api.sid_text(C.cast(user, C.POINTER(windows_files.PVOID))[0]),
                'defaultOwner': api.sid_text(C.cast(owner, C.POINTER(windows_files.PVOID))[0]),
                'integritySid': api.sid_text(C.cast(integrity, C.POINTER(windows_files.PVOID))[0]),
                'elevated': bool(C.cast(elevation, C.POINTER(windows_files.DWORD))[0]),
                'privilegesSha256': hashlib.sha256(privileges.raw).hexdigest(),
                'threadImpersonation': False}
    finally:
        api.close(process)


@pytest.fixture
def native_retention_process(record_property):
    if os.name != 'nt':
        pytest.skip('requires actual hosted Windows process and private NTFS APIs')
    from tests.fixtures.manual_app_handoff_native import require_ci, token_user_default_owner
    require_ci()
    api = windows_files._API()
    before = _hosted_token_state(api)
    root = windows_files.address(Path.home() / ('.unified-reset-retention-' + uuid.uuid4().hex))
    report = {'powerCutQualified': False, 'ordinaryInstalledResetQualified': False, 'cleanup': 'not-attempted',
              'python': sys.version, 'windows': tuple(sys.getwindowsversion()),
              'scope': 'existing hosted process; not an ordinary-user or new-logon qualification',
              'tokenBefore': before, 'tokenRestored': False}
    try:
        # The existing process-owner fixture changes only the default owner of
        # newly created files, then restores it. Actual subprocess/reference
        # checks run unchanged with the hosted process token, not impersonation.
        with token_user_default_owner():
            active = report['token'] = _hosted_token_state(api)
            assert active['defaultOwner'] == active['user'] == before['user']
            assert {key: value for key, value in active.items() if key != 'defaultOwner'} == {
                key: value for key, value in before.items() if key != 'defaultOwner'}
            with windows_files.directory(root, owned_root=root, create=True) as pinned:
                report['rootIdentity'] = pinned.identity()[-1][1]
                report['filesystem'] = 'local-fixed-NTFS'
            try:
                yield SimpleNamespace(root=root, api=api, report=report)
            finally:
                with windows_files.directory(root, owned_root=root) as pinned:
                    assert pinned.identity()[-1][1] == report['rootIdentity']
                shutil.rmtree(root)
                report['cleanup'] = 'owned-root-removed'
    except BaseException as error:
        report['failure'] = _closed_exception(error)
        raise
    finally:
        report['tokenRestored'] = _hosted_token_state(api) == before
        record_property('native_reset_discriminator', json.dumps(report, sort_keys=True))
        print('native_reset_discriminator=' + json.dumps(report, sort_keys=True))
        assert report['tokenRestored']


def _flush_status(case, handle, stage):
    # https://learn.microsoft.com/windows-hardware/drivers/ddi/ntifs/nf-ntifs-ntflushbuffersfileex
    # Measure the user-mode export separately from Win32 FlushFileBuffers. This
    # does not fill the documented directory-access/support gap by assertion.
    class IoStatus(C.Structure):
        # IO_STATUS_BLOCK's first member is the pointer-sized Status/Pointer union.
        _fields_ = [('status', C.c_size_t), ('information', C.c_size_t)]
    function = C.WinDLL('ntdll').NtFlushBuffersFileEx
    function.argtypes = [windows_files.HANDLE, windows_files.DWORD, windows_files.PVOID,
                         windows_files.DWORD, C.POINTER(IoStatus)]
    function.restype = C.c_int32
    C.set_last_error(0)
    win32 = bool(case.api.FlushFileBuffers(handle))
    winerror = 0 if win32 else C.get_last_error()
    result = IoStatus(0xFFFFFFFF, 0)
    status = function(handle, 0, None, 0, C.byref(result)) & 0xFFFFFFFF
    row = {'stage': stage, 'win32Success': win32, 'winerror': winerror,
           'ntStatus': f'{status:08x}', 'ioStatus': f'{result.status & 0xFFFFFFFF:08x}'}
    case.report.setdefault('flushes', []).append(row)
    return row


def test_native_discriminator_ntfs_directory_namespace_flush(native_discriminator):
    case, rows = native_discriminator, []
    with _flush_directory(case, case.root) as (parent, _):
        child = case.root / 'member'
        with case.api.private_security(directory=True) as security:
            case.api.ok(case.api.CreateDirectoryW(str(child), C.byref(security)))
        with _flush_directory(case, child) as (directory, _):
            rows.append(_flush_status(case, directory, 'created-child-directory'))
        rows.append(_flush_status(case, parent, 'created-directory-parent'))
        path, final = case.root / 'temporary.json', case.root / 'state.json'
        handle = case.api.open(path, create=True)
        try:
            identity = windows_files._identity(case.api.info(handle, path, directory=False))
            case.api.write(handle, b'{"intent":"synthetic"}\n')
            case.api.flush(handle)
            case.api.move(handle, final, replace=False)
            assert windows_files._identity(case.api.info(handle, final, directory=False)) == identity
            rows.append(_flush_status(case, parent, 'handle-rename-parent'))
            case.api.discard(handle, final, identity)
        finally:
            case.api.close(handle)
        assert not final.exists()
        rows.append(_flush_status(case, parent, 'file-deletion-parent'))
        # Exact retained directory handle; no path-delete durability shortcut.
        with _flush_directory(case, child, delete=True) as (directory, _):
            delete = windows_files.BYTE(1)
            case.api.ok(case.api.SetFileInformationByHandle(directory, 4, C.byref(delete), 1))
        assert not child.exists()
        rows.append(_flush_status(case, parent, 'directory-deletion-parent'))
    # The Win32 results remain separate observations. The candidate NT call must
    # actually complete its documented flags=0 operation at EVERY boundary.
    assert all(row['ntStatus'] == row['ioStatus'] == '00000000' for row in rows), rows


def test_native_discriminator_flush_requires_write_access(native_discriminator):
    case = native_discriminator
    with _flush_directory(case, case.root, writable=False) as (handle, _):
        row = _flush_status(case, handle, 'read-only-directory-refusal')
    assert row['ntStatus'] == 'c0000022', row  # STATUS_ACCESS_DENIED, no write/append access.


def test_native_retention_flush_overlaps_unchanged_private_pins(native_discriminator):
    case = native_discriminator
    # The earlier discriminator used only a share3 write handle. This exercises
    # the actual metadata-only share1 pins without weakening their access or
    # sharing. A real refusal fails; it must never become a no-op barrier.
    with windows_files.directory(case.root, owned_root=case.root) as pinned:
        before = pinned.identity()
        pinned.flush()
        pinned.create_directory('member')
        with pytest.raises(FileExistsError):
            pinned.create_directory('member')
        with pinned.publish_stream('large-ledger.json') as stream:
            stream.write(json.dumps({'entries': 'x' * (1024 * 1024 + 1)}).encode())
        pinned.flush('large-ledger.json')
        pinned.flush()
        assert pinned.identity() == before
        with pinned.open_payload('large-ledger.json') as stream:
            assert len(json.load(stream)['entries']) == 1024 * 1024 + 1
        with pytest.raises(ValueError):
            pinned.read_private('large-ledger.json', limit=1024 * 1024)
    case.report['productionFlush'] = {'metadataPinsUnchanged': True,
                                      'directoryAndFileFlush': True, 'ordinaryInstalledResetQualified': False}


def test_native_retention_archive_lease_order_and_exact_pruning(native_retention_process, monkeypatch):
    import io
    import tarfile
    from amplifier_web import reset_retention as policy
    case = native_retention_process
    transitions = []
    write = policy._write
    def recorded(path, value):
        write(path, value)
        if path.name == 'state.json':
            transitions.append(copy.deepcopy(value))
    monkeypatch.setattr(policy, '_write', recorded)
    with policy.lease(case.root) as owner:
        # The real kernel lease excludes a second open owner. No FileLock
        # simulation, process death, directory policy change or other account.
        with pytest.raises(BlockingIOError):
            with policy.lease(case.root):
                pytest.fail('retention lease overlapped')
        operations = []
        for _ in range(2):
            operation = owner.begin('in-app', coverage='cleanStart', operation=uuid.uuid4().hex,
                                    receipt={'clientId': 'native-check', 'tokenHash': 'a' * 64})
            operations.append(operation)
            archive = case.root / 'backups' / operation / 'private-state.tar.gz'
            content = b'synthetic retained recovery' * 100000
            with recovery._private_backup_archive(archive) as output:
                item = tarfile.TarInfo('synthetic')
                item.size, item.mode = len(content), 0o600
                output.addfile(item, io.BytesIO(content))
            with windows_files.directory(archive.parent, owned_root=case.root) as pinned:
                with pinned.open_payload(archive.name) as stream:
                    with tarfile.open(fileobj=stream, mode='r:gz') as saved:
                        assert saved.extractfile('synthetic').read() == content
            owner.clean_start_effect(operation, 'started')
            owner.clean_start_effect(operation, 'committed')
            owner.succeed(operation)
        before_cleanup = copy.deepcopy(owner.state)
        # These faithful boundary observers run only around cleanup. Its owner
        # still catches/reports failures and retains the original recovery set.
        detail = case.report['retentionCleanup'] = {}
        with monkeypatch.context() as observed:
            for target, name, stage in (
                (policy.Retention, 'validate', 'validate-members'),
                (policy, '_assert_unused', 'process-references'),
                (policy, 'remove_member', 'remove-member'),
                (policy, '_write', 'publish-ledger'),
            ):
                observed.setattr(target, name,
                    _observed_retention_call(detail, stage, getattr(target, name)))
            report = owner.cleanup()
        detail.update(_retention_error_summary(report, owner.state))
        assert report['cleanupComplete'] and report['retainedByCoverage'] == {'cleanStart': operations[-1]}
        assert owner.state['operations'][operations[0]]['cleanup'] == 'removed'
        assert all(not Path(row['path']).exists()
                   for row in owner.state['operations'][operations[0]]['members'])
        assert all(Path(row['path']).is_dir()
                   for row in owner.state['operations'][operations[-1]]['members'])
        assert before_cleanup in transitions
        first_deleting = next(i for i, state in enumerate(transitions)
                              if any(member.get('deleting') for row in state['operations'].values()
                                     for member in row['members']))
        assert transitions.index(before_cleanup) < first_deleting
    with policy.lease(case.root) as owner:
        assert owner.state['sequence'] == 2
        owner.intact(operations[-1], owner.state['operations'][operations[-1]])
        with pytest.raises(ValueError, match='separate CLI'):
            owner.begin('cli', tool_root=case.root / 'other')
    case.report['retentionAdapter'] = {'archiveVerified': True, 'kernelLockContention': True,
                                      'successBeforePruning': True, 'reopenedIntact': True,
                                      'ordinaryInstalledResetQualified': False, 'powerCutQualified': False}


def _settings_owner(case):
    from amplifier_foundation import settings
    from amplifier_web.preferences import SettingsStore
    lock = tomllib.loads((Path(__file__).parents[1] / 'uv.lock').read_text())
    selected = next(row['source']['git'].split('#')[1] for row in lock['package']
                    if row['name'] == 'amplifier-foundation')
    distribution = metadata.distribution('amplifier-foundation')
    original = json.loads(distribution.read_text('direct_url.json'))
    assert selected == original['vcs_info']['commit_id'] == '6636aee2daa53cf6af137d67a5184b22f46f8aff'
    # Git on native runners may materialize CRLF. Compare the immutable Python
    # source's Git line endings, not an incidental checkout setting.
    digest = hashlib.sha256(Path(settings.__file__).read_bytes().replace(b'\r\n', b'\n')).hexdigest()
    assert digest == '824486de3aab88c1a93559ba7a6778d227222c6fa33a2ea3680cfae59b1e603a'
    case.report['foundation'] = {'revision': selected, 'settingsSha256': digest}
    store = SettingsStore(case.root / 'app', shared_home=case.root / 'shared')
    return settings, store, store.path(case.root, 'global')


def _file_security(case, path, *, private=True):
    handle = case.api.open(path, metadata=True)
    try:
        identity = windows_files._identity(case.api.info(handle, path, directory=False))
        acl = case.api.validate_acl(handle, private=private)
        case.report.setdefault('settingsObjects', []).append({
            'name': path.name, 'identity': identity, 'owner': acl[0], 'private': private,
            'aclSha256': hashlib.sha256(json.dumps(acl).encode()).hexdigest()})
        return identity, acl
    finally:
        case.api.close(handle)


def test_native_discriminator_foundation_private_temporary_and_publication(native_discriminator, monkeypatch):
    case = native_discriminator
    settings, store, path = _settings_owner(case)
    events = []
    mkstemp, fsync, replace = settings.tempfile.mkstemp, settings.os.fsync, settings.os.replace
    def temporary(*args, **kwargs):
        fd, name = mkstemp(*args, **kwargs)
        try:
            assert Path(name).parent == path.parent and os.fstat(fd).st_size == 0
            with windows_files.directory(path.parent, owned_root=case.root) as pinned:
                assert pinned.identity()[-1][2][0] == case.api.sid
            _file_security(case, Path(name))  # Real inherited DACL BEFORE any YAML write.
            _file_security(case, Path(str(path) + '.lock'))  # Foundation is holding it now.
            events.append('private-empty-temp')
            return fd, name
        except BaseException:
            os.close(fd)
            Path(name).unlink()
            raise
    def flushed(fd):
        result = fsync(fd)
        events.append('file-flushed')
        return result
    def published(source, destination):
        assert Path(destination) == path
        _file_security(case, Path(source))
        assert events[-1] == 'file-flushed'
        result = replace(source, destination)
        _file_security(case, path)
        events.append('replaced')
        return result
    with monkeypatch.context() as observed:
        observed.setattr(settings.tempfile, 'mkstemp', temporary)
        observed.setattr(settings.os, 'fsync', flushed)
        observed.setattr(settings.os, 'replace', published)
        store.update(case.root, 'global', lambda value: value.update(
            voice={'preferred_model': 'synthetic'}, future={'retained': True}, updates={'autoInstall': False}))
        before_security = _file_security(case, path)[1]
        def clear_voice(value):
            value.pop('voice')
        store.update(case.root, 'global', clear_voice)
    assert store.read(case.root) == {'future': {'retained': True}, 'updates': {'autoInstall': False}}
    assert _file_security(case, path)[1] == before_security
    assert events == ['private-empty-temp', 'file-flushed', 'replaced'] * 2
    assert not list(path.parent.glob('.settings.yaml-*'))
    case.report['publication'] = {'events': events, 'retainedFields': True,
                                  'namespaceBarrierObserved': False}


def test_native_discriminator_foundation_same_lock_across_processes(native_discriminator):
    case = native_discriminator
    _settings, store, path = _settings_owner(case)
    store.update(case.root, 'global', lambda value: value.update(future={'retained': True}))
    before = path.read_bytes()
    # Default-DACL anonymous capture pipes can refuse under thread impersonation
    # before CreateProcess. Explicit private-file stdio needs no CreatePipe; the
    # contender still inherits the unchanged process token, not this thread token.
    output = case.root / 'lock-contender-output.txt'
    with output.open('x+b') as captured, FileLock(str(path) + '.lock', timeout=0):
        output_identity = _file_security(case, output)
        result = subprocess.run([sys.executable, '-I', '-B', '-c',
            'import sys; sys.path.insert(0, sys.argv[1]); from amplifier_web.preferences import SettingsStore\n'
            'from filelock import Timeout\n'
            'try: SettingsStore(sys.argv[2], shared_home=sys.argv[3]).update(sys.argv[2], "global", '
            'lambda value: value.update(forbidden=True))\n'
            'except Timeout: sys.exit(17)\n',
            str(Path(__file__).parents[1]), str(case.root / 'app'), str(path.parent)],
            stdin=subprocess.DEVNULL, stdout=captured, stderr=captured, timeout=20)
        captured.flush()
        output_bytes = os.fstat(captured.fileno()).st_size
        assert output_bytes <= 16384
        assert _file_security(case, output) == output_identity
    assert result.returncode == 17, {'returncode': result.returncode, 'outputBytes': output_bytes}
    assert path.read_bytes() == before
    store.update(case.root, 'global', lambda value: value.update(afterLock=True))
    assert store.read(case.root) == {'future': {'retained': True}, 'afterLock': True}
    case.report['lock'] = {'sameName': 'settings.yaml.lock', 'foundationTimeoutSeconds': 10,
                           'contenderReturncode': 17, 'originalRetained': True,
                           'contenderUsesInheritedProcessToken': True,
                           'stdio': 'private-file-no-anonymous-pipes', 'outputBytes': output_bytes}


def test_native_discriminator_foundation_sharing_refusal_keeps_original(native_discriminator, monkeypatch):
    case = native_discriminator
    settings, store, path = _settings_owner(case)
    store.update(case.root, 'global', lambda value: value.update(future={'retained': True}))
    before, identity = path.read_bytes(), _file_security(case, path)
    replace, failures = settings.os.replace, []
    def observed_replace(source, destination):
        assert Path(source).parent == path.parent and Path(destination) == path
        _file_security(case, Path(source))
        try:
            return replace(source, destination)
        except OSError as error:
            failures.append(error)
            case.report['sharing'] = {'stage': 'os.replace', 'winerror': error.winerror,
                                      'originalIdentityAndBytesRetained': False}
            raise
    handle = case.api.open(path, lock_pin=True)  # No DELETE sharing; real replace must refuse.
    try:
        with monkeypatch.context() as observed:
            observed.setattr(settings.os, 'replace', observed_replace)
            with pytest.raises(OSError) as error:
                store.update(case.root, 'global', lambda value: value.update(forbidden=True))
        # Windows can report ACCESS_DENIED or SHARING_VIOLATION for this exact
        # replacement. An earlier unrelated PermissionError is not this proof.
        assert len(failures) == 1 and error.value is failures[0]
        assert error.value.winerror in (5, 32)
    finally:
        case.api.close(handle)
    assert path.read_bytes() == before and _file_security(case, path) == identity
    assert not list(path.parent.glob('.settings.yaml-*'))
    case.report['sharing']['originalIdentityAndBytesRetained'] = True
    case.report['sharing']['temporaryRemoved'] = True


def _synthetic_foreign_read_acl(case, path):
    """Change only this test's owned file; never normalize a product input."""
    descriptor = windows_files.PVOID()
    case.api.ok(case.api.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f'D:P(A;;FA;;;{case.api.sid})(A;;FA;;;SY)(A;;FR;;;WD)',
        1, C.byref(descriptor), None))
    function = C.WinDLL('advapi32', use_last_error=True).SetFileSecurityW
    function.argtypes, function.restype = [C.c_wchar_p, windows_files.DWORD, windows_files.PVOID], windows_files.BOOL
    try:
        case.api.ok(function(str(path), 0x80000004, descriptor))
    finally:
        case.api.LocalFree(descriptor)
    with pytest.raises(PermissionError):
        _file_security(case, path)  # Prove the synthetic unsafe input actually exists.
    # Non-private metadata validation admits this read-only ACE solely so the
    # test can compare the exact unsafe ACL after refusal; it is not admission.
    return _file_security(case, path, private=False)


def test_native_discriminator_reset_revalidates_global_settings_before_mutation(native_discriminator, monkeypatch):
    from amplifier_web.setup import SetupManager
    import filelock
    case = native_discriminator
    phases = []
    # The retained original measured raw SettingsStore admission. Reset's
    # private-input boundary is its real participant snapshot/revalidation,
    # while Foundation remains the same locked reader and publication owner.
    case.report['resetParticipant'] = {'rawStorePrivacyClaim': False, 'phases': phases}
    for boundary in ('preview', 'locked-revalidation'):
        scoped = SimpleNamespace(root=case.root / boundary, api=case.api, report=case.report)
        settings, store, path = _settings_owner(scoped)
        initial = {'config': {'providers': [{'module': 'provider-openai', 'config': {}}]},
                   'decision_models': {'connections': {}}, 'image_generation': {'mode': 'provider'},
                   'future': {'retained': True}}
        store.update(scoped.root, 'global', lambda value: value.update(copy.deepcopy(initial)))
        manager = SetupManager(scoped.root / 'app', store=store)
        expected = manager.clean_start_snapshot()
        before, identity = path.read_bytes(), _file_security(case, path)
        row = {'boundary': boundary, 'lockHeld': False, 'revalidationCalls': 0,
               'publicationCalls': 0, 'refused': False, 'preserved': False}
        phases.append(row)
        unsafe, values, held = [], [], []
        read_yaml, write, require_snapshot = settings.read_yaml, settings.atomic_write, reset.require_snapshot

        def make_unsafe():
            unsafe.append(_synthetic_foreign_read_acl(case, path))
            assert unsafe[-1][0] == identity[0]

        @contextmanager
        def locked_change(name, **options):
            assert Path(name) == Path(str(path) + '.lock') and options == {'timeout': 10}
            with FileLock(name, **options) as lock:
                assert lock.is_locked
                _file_security(case, Path(name))
                held.append(lock)
                row['lockHeld'] = True
                make_unsafe()  # After preview and inside the actual Foundation lock.
                try:
                    yield lock
                finally:
                    held.pop()

        def read(actual):
            assert held and held[0].is_locked and Path(actual) == path
            value = read_yaml(actual)
            values.append(value)
            return value

        def revalidate(actual, root, prior):
            assert held and held[0].is_locked and actual == path and prior == expected['settings']
            row['revalidationCalls'] += 1
            return require_snapshot(actual, root, prior)

        def publish(*args, **kwargs):
            row['publicationCalls'] += 1
            return write(*args, **kwargs)  # Observe the real writer; never replace it.

        with monkeypatch.context() as observed:
            observed.setattr(settings, 'atomic_write', publish)
            if boundary == 'preview':
                make_unsafe()
            else:
                observed.setattr(filelock, 'FileLock', locked_change)
                observed.setattr(settings, 'read_yaml', read)
                observed.setattr(reset, 'require_snapshot', revalidate)
            with pytest.raises(PermissionError, match='DACL grants foreign access'):
                if boundary == 'preview':
                    manager.clean_start_snapshot()
                else:
                    manager.clean_start(expected)
            row['refused'] = True
        assert len(unsafe) == 1 and path.read_bytes() == before
        assert _file_security(case, path, private=False) == unsafe[0]
        assert row['publicationCalls'] == 0 and not list(path.parent.glob('.settings.yaml-*'))
        assert values == ([] if boundary == 'preview' else [initial])
        assert row['revalidationCalls'] == (0 if boundary == 'preview' else 1)
        row['preserved'] = True
