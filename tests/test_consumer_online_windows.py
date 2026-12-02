"""Online lifecycle and temporary native launcher files; no installed app is touched."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_online_windows as online
from amplifier_web import windows_files, windows_consumer as consumer, windows_service as service
from amplifier_web import application_generations as generations
from tests.test_windows_packaged_host import payload as make_payload


@pytest.fixture
def private(monkeypatch):
    monkeypatch.setattr(online.payload, "target", lambda: "windows-x86_64")
    published = []
    @contextmanager
    def directory(path, *, owned_root, create=False):
        path = Path(path)
        assert path.is_relative_to(owned_root)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        if not path.is_dir():
            raise FileNotFoundError(path)
        class Owned:
            def read_private(self, name, *, limit):
                value = (path / name).read_bytes()
                assert len(value) <= limit
                return value
            def publish_private(self, name, value, *, replace=False):
                with (path / name).open('wb' if replace else 'xb') as output:
                    output.write(value)
                published.append((path, name, value, replace))
            @contextmanager
            def removal_private(self, name, checksum):
                target = path / name
                assert hashlib.sha256(target.read_bytes()).hexdigest() == checksum
                def remove():
                    assert hashlib.sha256(target.read_bytes()).hexdigest() == checksum
                    target.unlink()
                yield remove
            def remove_private(self, name, checksum):
                with self.removal_private(name, checksum) as remove:
                    remove()
        yield Owned()
    monkeypatch.setattr(windows_files, 'address', lambda path: Path(path))
    monkeypatch.setattr(windows_files, 'directory', directory)
    monkeypatch.setattr(consumer, '_one_at_a_time', lambda root: nullcontext())
    monkeypatch.setattr(service, '_read', lambda *args: ({'state': 3, 'instances': 0}, None))
    return published


@pytest.fixture
def selected(tmp_path):
    source = tmp_path / 'selected'
    delivery = make_payload(source, '2.0.0', 'b' * 40)
    manifest = json.loads((source / 'bundle.json').read_bytes())
    for name in ('uv/uv.exe', 'uv/LICENSE-MIT', 'git/cmd/git.exe', 'git/bin/bash.exe', 'amplifier-unified.exe'):
        path = source / 'setup/windows' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        raw = b'MZ synthetic helper ' + name.encode()
        path.write_bytes(raw); path.chmod(0o644)
        manifest['files'].append({'path': path.relative_to(source).as_posix(), 'size': len(raw),
                                 'mode': 0o644, 'sha256': hashlib.sha256(raw).hexdigest()})
    raw = json.dumps(manifest).encode(); (source / 'bundle.json').write_bytes(raw)
    delivery['manifestSha256'] = hashlib.sha256(raw).hexdigest()
    return source, delivery, manifest


def request(root, selected):
    source, delivery, manifest = selected
    return {'schemaVersion': 1, 'action': 'install', 'destination': str(root), 'payload': str(source),
            'version': '2.0.0', 'revision': 'b' * 40, 'target': 'windows-x86_64',
            'channel': 'preview', 'delivery': delivery, 'yes': True, 'repair': True,
            'noOpen': True, 'startup': False}


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
def test_native_setup_binds_complete_payload_to_executing_architecture(tmp_path, monkeypatch, target):
    source = tmp_path / 'verified'
    delivery = make_payload(source, '2.0.0', 'b' * 40, target=target)
    monkeypatch.setattr(online.payload, 'target', lambda: target)
    monkeypatch.setattr(online, 'sys', SimpleNamespace(prefix=str(source / 'python')))
    monkeypatch.setattr(online, '__file__', str(source / 'python/Lib/site-packages/amplifier_web/consumer_online_windows.py'))
    value = {'channel': 'preview', 'delivery': delivery, 'version': '2.0.0',
             'revision': 'b' * 40, 'target': target, 'payload': str(source)}
    assert online._verified(value)[2]['target'] == target
    other = 'windows-x86_64' if target == 'windows-aarch64' else 'windows-aarch64'
    monkeypatch.setattr(online.payload, 'target', lambda: other)
    with pytest.raises(ValueError, match='release selection'):
        online._verified(value)


@pytest.mark.parametrize(('system', 'machine', 'expected'), [
    ('win32', 'ARM64', 'windows-aarch64'), ('win32', 'AMD64', 'windows-x86_64'),
    ('linux', 'aarch64', None), ('darwin', 'arm64', None),
])
def test_windows_lifecycle_uses_common_native_target_rule(monkeypatch, system, machine, expected):
    from amplifier_web import release_channels
    monkeypatch.setattr(release_channels, 'sys', SimpleNamespace(platform=system))
    monkeypatch.setattr(release_channels.platform, 'machine', lambda: machine)
    if expected:
        assert online.payload.target() == expected
    else:
        with pytest.raises(ValueError, match='native interpreter'):
            online.payload.target()


@pytest.mark.asyncio
async def test_fresh_stages_verified_bytes_and_uses_the_installed_child(tmp_path, monkeypatch, private, selected):
    root = tmp_path / 'install'
    monkeypatch.setattr(online, '_verified', lambda value: selected)
    calls = []
    async def child(actual_root, python, value, phase):
        calls.append((actual_root, python, phase))
        assert online.payload.read is not None  # The receipt owner remains unchanged.
        receipt = json.loads((root / online.payload.RECEIPT).read_bytes())
        assert receipt['delivery'] == selected[1]
        assert (root / 'uv/uv.exe').read_bytes() == (selected[0] / 'setup/windows/uv/uv.exe').read_bytes()
        assert online._started(root)['id'] == value['operation']
        return online._result(root, 'installed', 'Stopped')
    monkeypatch.setattr(online, '_child', child)
    before = (selected[0] / 'bundle.json').read_bytes()
    result = await online.run(request(root, selected))
    assert result['status'] == 'installed'
    assert calls == [(root, root / 'host/python/python.exe', 'fresh')]
    assert not (root / online.uninstall.STARTED).exists()
    assert (selected[0] / 'bundle.json').read_bytes() == before
    assert (root / 'host/bundle.json').read_bytes() == before


@pytest.mark.asyncio
async def test_unknown_child_retains_operation_and_next_entry_does_not_repeat(tmp_path, monkeypatch, private, selected):
    root = tmp_path / 'install'
    monkeypatch.setattr(online, '_verified', lambda value: selected)
    calls = []
    async def child(*args):
        calls.append(args)
        return online._result(root, 'unknown', 'No confirmed outcome')
    monkeypatch.setattr(online, '_child', child)
    first = await online.run(request(root, selected))
    raw = (root / online.uninstall.STARTED).read_bytes()
    second = await online.run(request(root, selected))
    assert first['status'] == second['status'] == 'unknown'
    assert len(calls) == 1 and (root / online.uninstall.STARTED).read_bytes() == raw


@pytest.mark.asyncio
async def test_confirmation_and_adoption_intent_refuse_before_creating_files(tmp_path, monkeypatch, private, selected):
    root = tmp_path / 'install'
    value = request(root, selected)
    monkeypatch.setattr(online, '_verified', lambda value: pytest.fail('no download/staging effect'))
    result = await online.run({**value, 'yes': False})
    assert result['status'] == 'confirmation-required' and not root.exists()
    with pytest.raises(ValueError, match='No existing'):
        await online.run({**value, 'adoptExisting': True})
    assert not root.exists()


def test_helpers_refuse_unlisted_or_changed_tools_without_replacing_existing(tmp_path, private, selected):
    source, delivery, manifest = selected
    root = tmp_path / 'install'; root.mkdir()
    changed = source / 'setup/windows/uv/uv.exe'
    changed.write_bytes(b'changed')
    with pytest.raises(ValueError, match='changed during copying'):
        online._helpers(root, source, manifest)
    assert not (root / 'git').exists()
    with pytest.raises(FileExistsError):
        online._helpers(root, source, manifest)


def test_helpers_publish_only_the_bounded_command_through_its_private_owner(tmp_path, private, selected):
    source, _, manifest = selected
    root = tmp_path / 'install'
    online._helpers(root, source, manifest)
    raw = (source / 'setup/windows/amplifier-unified.exe').read_bytes()
    assert private == [(root / 'bin', 'amplifier-unified.exe', raw, False)]
    for name in ('uv/uv.exe', 'git/cmd/git.exe'):
        assert (root / name).read_bytes() == (source / 'setup/windows' / name).read_bytes()


@pytest.mark.parametrize('change', ['size', 'digest', 'oversize'])
def test_helpers_refuse_unverified_command_before_private_publication(tmp_path, private, selected, change):
    source, _, manifest = selected
    root = tmp_path / 'install'
    entry = next(row for row in manifest['files'] if row['path'] == 'setup/windows/amplifier-unified.exe')
    if change == 'size':
        entry['size'] += 1
    elif change == 'digest':
        entry['sha256'] = '0' * 64
    else:
        raw = b'MZ' + b'x' * online.payload.MAX_LAUNCHER_BYTES
        (source / entry['path']).write_bytes(raw)
        entry.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    with pytest.raises(ValueError, match='command launcher changed or exceeds'):
        online._helpers(root, source, manifest)
    assert private == []
    assert not (root / 'bin/amplifier-unified.exe').exists()


def test_helpers_keep_an_existing_command_without_overwrite(tmp_path, private, selected):
    source, _, manifest = selected
    root = tmp_path / 'install'
    (root / 'bin').mkdir(parents=True)
    target = root / 'bin/amplifier-unified.exe'
    target.write_bytes(b'MZ existing command')
    with pytest.raises(FileExistsError):
        online._helpers(root, source, manifest)
    assert target.read_bytes() == b'MZ existing command'
    assert private == []


@pytest.mark.skipif(os.name != 'nt', reason='Requires Windows TokenUser/NTFS/private DACL')
def test_native_helpers_publish_private_command_without_changing_token_owner(tmp_path):
    import shutil
    import uuid

    files, c = windows_files, windows_files.C
    api = files._API()
    def token_facts():
        token = files.HANDLE()
        api.ok(api.OpenProcessToken(api.GetCurrentProcess(), 8, c.byref(token)))
        try:
            size = files.DWORD()
            api.GetTokenInformation(token, 4, None, 0, c.byref(size))  # Read-only TokenOwner.
            assert 0 < size.value <= 4096
            buffer = c.create_string_buffer(size.value)
            api.ok(api.GetTokenInformation(token, 4, buffer, size, c.byref(size)))
            owner = api.sid_text(c.cast(buffer, c.POINTER(files.PVOID))[0])
            elevated = files.DWORD()
            api.ok(api.GetTokenInformation(token, 20, c.byref(elevated), c.sizeof(elevated), c.byref(size)))
            return owner, bool(elevated.value)
        finally:
            api.close(token)
    default_owner, elevated = token_facts()
    owner_kind = ('token-user' if default_owner == api.sid else
                  'administrators' if default_owner == 'S-1-5-32-544' else 'other')
    print(f'native launcher custody: elevated={elevated}, tokenDefaultOwner={owner_kind}')

    # Keep the actual elevated/default-owner token: no test-only normalization.
    # Only this unique synthetic folder is created below the ordinary profile.
    root = files.address(Path.home() / ('.unified-launcher-test-' + uuid.uuid4().hex))
    assert not root.exists()
    source = tmp_path / 'source'
    manifest = {'files': []}
    contents = b'MZ synthetic private launcher'
    for name in ('uv/uv.exe', 'git/cmd/git.exe', 'amplifier-unified.exe'):
        path = source / 'setup/windows' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        manifest['files'].append({'path': path.relative_to(source).as_posix(),
                                 'size': len(contents), 'sha256': hashlib.sha256(contents).hexdigest()})
    try:
        with files.directory(root / 'bin', owned_root=root, create=True) as owned:
            # Reproduce the old writer with inert bytes. Under the hosted
            # elevated token, this unchanged reader must refuse that ownership.
            (root / 'bin/raw-default.exe').write_bytes(contents)
            if default_owner != api.sid:
                with pytest.raises(PermissionError, match='trusted ownership'):
                    owned.read_private('raw-default.exe', limit=online.payload.MAX_LAUNCHER_BYTES)
        online._helpers(root, source, manifest)
        with files.directory(root / 'bin', owned_root=root) as owned:
            assert owned.read_private('amplifier-unified.exe', limit=online.payload.MAX_LAUNCHER_BYTES) == contents
        manifest['files'].reverse()  # Exercise the command before the already-copied tools.
        with pytest.raises(FileExistsError):
            online._helpers(root, source, manifest)
        with files.directory(root / 'bin', owned_root=root) as owned:
            assert owned.read_private('amplifier-unified.exe', limit=online.payload.MAX_LAUNCHER_BYTES) == contents
        assert token_facts() == (default_owner, elevated)
        print('native launcher custody: launcherOwner=token-user, privateRead=passed')
    finally:
        if root.exists():
            shutil.rmtree(root)
        assert not root.exists()
        print('native launcher custody: syntheticCleanup=passed')


def test_only_complete_same_program_setup_supplies_channel(tmp_path, monkeypatch, private):
    root = tmp_path / 'install'; home = root / 'app'; home.mkdir(parents=True)
    monkeypatch.setattr(online.paths, 'from_home', lambda value: root)
    monkeypatch.setattr(online.payload, 'record', lambda home: {'version': '2.0.0', 'revision': 'b' * 40})
    monkeypatch.setattr(generations, 'active', lambda home: None)
    complete = {'schema': 1, 'packaged': True, 'version': '2.0.0', 'revision': 'b' * 40,
                'releaseChannel': 'experimental', 'channelSetupOperation': 'a' * 32}
    (root / online.uninstall.COMPLETE).write_text(json.dumps(complete))
    assert online.setup_channel(home) == {'channel': 'experimental', 'operation': 'a' * 32,
                                           'version': '2.0.0', 'revision': 'b' * 40}
    monkeypatch.setattr(generations, 'active', lambda home: {'version': '3.0.0', 'revision': 'c' * 40})
    assert online.setup_channel(home) is None
    assert json.loads((root / online.uninstall.COMPLETE).read_text()) == complete


def test_ordinary_script_has_no_native_setup_channel(tmp_path, monkeypatch):
    monkeypatch.setattr(online.paths, 'from_home', lambda value: pytest.fail('not a packaged installation'))
    assert online.setup_channel(tmp_path / 'ordinary-data') is None


@pytest.mark.asyncio
async def test_native_finish_uses_authenticated_health_not_launch_return_shape(tmp_path, monkeypatch, private):
    root = tmp_path / 'install'; (root / 'app').mkdir(parents=True)
    calls = []
    monkeypatch.setattr(online.payload, 'record', lambda home: {
        'version': '2.0.0', 'revision': 'b' * 40, 'delivery': {}})
    monkeypatch.setattr(consumer, 'audit', lambda root: calls.append('audit'))
    monkeypatch.setattr(consumer, 'integrate', lambda root: calls.append('integrate'))
    async def launch(root, **kwargs):
        calls.append(('launch', kwargs))
        return {'background': True}  # Actual owner does not promise an `ok` field.
    async def health(root):
        calls.append('health'); return {'ok': True}
    monkeypatch.setattr(consumer, 'launch', launch)
    monkeypatch.setattr(online.payload, 'observe_installed', health)
    value = {'kind': 'fresh', 'operation': 'a' * 32, 'version': '2.0.0', 'revision': 'b' * 40,
             'channel': 'preview', 'noOpen': True, 'delivery': {}}
    result = await online._finish(root, value, fresh=True)
    assert result['status'] == 'ready'
    assert calls == ['audit', 'integrate', ('launch', {'open_browser': False}), 'health']
    complete = json.loads((root / online.uninstall.COMPLETE).read_bytes())
    assert complete['releaseChannel'] == 'preview' and complete['channelSetupOperation'] == 'a' * 32


@pytest.mark.asyncio
async def test_stopped_installation_never_starts_on_finish(tmp_path, monkeypatch, private):
    root = tmp_path / 'install'; (root / 'app').mkdir(parents=True)
    monkeypatch.setattr(online.payload, 'record', lambda home: {
        'version': '2.0.0', 'revision': 'b' * 40, 'delivery': {}})
    monkeypatch.setattr(consumer, 'audit', lambda root: None)
    monkeypatch.setattr(consumer, 'integrate', lambda root: None)
    monkeypatch.setattr(consumer, 'launch', lambda *args, **kwargs: pytest.fail('no implicit start'))
    value = {'kind': 'fresh', 'operation': 'a' * 32, 'version': '2.0.0', 'revision': 'b' * 40,
             'channel': 'recommended', 'startup': False, 'delivery': {}}
    assert (await online._finish(root, value, fresh=True))['status'] == 'installed'


@pytest.mark.asyncio
async def test_changed_operation_never_enters_native_effect(tmp_path, monkeypatch, private):
    root = tmp_path / 'install'; root.mkdir()
    value = {'schema': 1, 'kind': 'online-setup', 'id': 'a' * 32, 'root': str(root), 'selection': {}}
    (root / online.uninstall.STARTED).write_text(json.dumps(value))
    monkeypatch.setattr(online.payload, 'installation', lambda root: pytest.fail('no effect'))
    with pytest.raises(ValueError, match='operation changed'):
        await online._effect({'root': str(root), 'operation': 'b' * 32, 'delivery': {}, 'phase': 'fresh'})


def composed(version='2.0.0', sequence=8, revision='b' * 40):
    from tests.test_release_channels import recipe
    from amplifier_web.release_channels import delivery
    value = {**recipe(version, sequence), 'target': 'windows-x86_64', 'revision': revision}
    return delivery({'recipe': value})


@pytest.mark.parametrize('kind', ['consumer', 'script'])
@pytest.mark.parametrize('active', [False, True])
@pytest.mark.asyncio
async def test_older_channel_refuses_under_setup_lock_before_marker_or_staging(tmp_path, monkeypatch, private, selected, kind, active):
    root = tmp_path / 'installed'; root.mkdir()
    home = root / 'kept-home'; home.mkdir()
    binding = {'prefix': str(root / 'old-tools'), 'digest': 'c' * 64}
    found = online._result(root, 'installed', 'Existing', kind=kind, home=str(home),
        selection={'bootstrap': binding}, operation=None, channel='experimental')
    lock = {'held': False}
    @contextmanager
    def locked(path):
        lock['held'] = True
        try:
            yield
        finally:
            lock['held'] = False
    monkeypatch.setattr(consumer, '_one_at_a_time', locked)
    monkeypatch.setattr(online, 'discover', lambda _: found)
    incoming = composed(sequence=7)
    monkeypatch.setattr(online, '_verified', lambda _: (selected[0], incoming, selected[2]))
    current = {'version': '2.0.0' if kind == 'consumer' or active else '3.0.0',
               'revision': 'b' * 40, 'consumerBundle': composed(sequence=8)}
    def current_target(_):
        assert lock['held']
        return current if active else None
    monkeypatch.setattr(generations, 'active', current_target)
    monkeypatch.setattr(generations, 'verify_candidate',
                        lambda _: pytest.fail('Version ordering must not depend on old program health'))
    monkeypatch.setattr(online.payload, 'record', lambda _: current)
    from amplifier_web import windows_launcher_refresh
    monkeypatch.setattr(windows_launcher_refresh, 'launcher_facts',
                        lambda _: {**current, 'identity': binding})
    monkeypatch.setattr(online, '_initial', lambda *args: pytest.fail('no staging'))
    monkeypatch.setattr(online, '_child', lambda *args: pytest.fail('no service effect'))
    with pytest.raises(ValueError, match='newer than the selected channel'):
        await online.run(request(root, selected))
    assert not (root / online.uninstall.STARTED).exists()
    assert {p.name for p in root.iterdir()} == {'kept-home'}


def test_same_sequence_cannot_replace_bytes_but_same_recipe_repair_is_allowed(tmp_path, monkeypatch):
    home = tmp_path / 'home'
    current = {'version': '2.0.0', 'delivery': composed()}
    monkeypatch.setattr(generations, 'active', lambda _: None)
    monkeypatch.setattr(online.payload, 'record', lambda _: current)
    found = {'kind': 'consumer', 'home': str(home)}
    online._not_older(found, composed())
    changed = composed()
    changed['recipe']['runtime']['sha256'] = '0' * 64
    with pytest.raises(ValueError, match='sequence changed'):
        online._not_older(found, changed)
    online._not_older(found, composed(sequence=9))


@pytest.mark.asyncio
async def test_existing_consumer_finish_preserves_shell_entries(tmp_path, monkeypatch, private):
    root = tmp_path / 'install'; (root / 'app').mkdir(parents=True)
    calls = []
    monkeypatch.setattr(online.payload, 'record', lambda home: {
        'version': '2.0.0', 'revision': 'b' * 40, 'delivery': {}})
    monkeypatch.setattr(consumer, 'audit', lambda root: pytest.fail('existing qualification is retained'))
    from amplifier_web import windows_consumer_shell as shell
    monkeypatch.setattr(consumer, 'integrate', lambda root: pytest.fail('keep existing entries'))
    monkeypatch.setattr(shell, 'preserve', lambda root, version, **options: calls.append((root, version, options)))
    monkeypatch.setattr(consumer, 'launch', lambda *args, **kwargs: pytest.fail('keep stopped'))
    value = {'kind': 'consumer', 'operation': 'a' * 32, 'version': '2.0.0', 'revision': 'b' * 40,
             'channel': 'recommended', 'startup': False, 'delivery': {}}
    assert (await online._finish(root, value, fresh=False))['status'] == 'installed'
    assert calls == [(root, '2.0.0', {'home': root / 'app'})]


@pytest.fixture
def finished_repair(tmp_path, monkeypatch, private, selected):
    from amplifier_web import windows_launcher_refresh as refresh, windows_consumer_shell as shell
    root = tmp_path / 'install'
    home = root / 'app'
    services = home / 'config/services'; services.mkdir(parents=True)
    (root / 'temp').mkdir()
    value = {**request(root, selected), 'root': str(root), 'kind': 'consumer', 'operation': 'a' * 32,
             'phase': 'finish', 'startup': True}
    started = {'schema': 1, 'kind': 'online-setup', 'id': value['operation'], 'root': str(root),
               'selection': value['delivery'], 'phase': 'preparing'}
    path = root / 'temp' / ('online-' + value['operation'] + '-finish.json')
    path.write_text(json.dumps(value))
    (root / online.uninstall.STARTED).write_text(json.dumps(started))
    (root / online.uninstall.COMPLETE).write_text(json.dumps(online._complete(value)))
    for name in (online.payload.RECEIPT, online.payload.QUALIFICATION):
        (root / name).write_text('{}')
    current = {key: value[key] for key in ('version', 'revision', 'delivery')}
    state = {'calls': [], 'observation': {'state': 3, 'instances': 0}, 'handoff': False,
             'spec': SimpleNamespace(registration_id='c' * 32), 'current': current}
    owner = SimpleNamespace(spec=state['spec'], launcher=online.payload.prefix(root),
                            handoff_in_flight=lambda: state['handoff'])
    monkeypatch.setattr(online.payload, 'record', lambda home: state['current'])
    monkeypatch.setattr(online.payload, 'runtime', lambda actual: state['calls'].append('payload-verified'))
    monkeypatch.setattr(refresh, '_lock', lambda home: nullcontext())
    monkeypatch.setattr(refresh, 'TaskService', lambda home: owner)
    monkeypatch.setattr(service, '_read', lambda home: (state['observation'], state['spec']))
    monkeypatch.setattr(generations, 'active', lambda home: None)
    monkeypatch.setattr(shell, 'preserve', lambda *args, **kwargs: state['calls'].append('preserve'))
    monkeypatch.setattr(consumer, 'integrate', lambda *args: pytest.fail('do not create app entries'))
    monkeypatch.setattr(consumer, 'launch', lambda *args, **kwargs: pytest.fail('never start during continuation'))
    monkeypatch.setattr(online, '_cleanup_maintenance', lambda *args: pytest.fail('no maintenance replay'))
    return SimpleNamespace(root=root, home=home, services=services, request=value, path=path,
                           state=state, owner=owner, started=started)


def test_explicit_finish_uses_saved_completed_payload_and_keeps_original_start_request_stopped(finished_repair):
    saved = finished_repair
    complete = (saved.root / online.uninstall.COMPLETE).read_bytes()
    result = online.continue_finish(saved.path)
    assert result['status'] == 'installed' and result['continued'] is True
    assert saved.state['calls'] == ['payload-verified', 'preserve']
    assert (saved.root / online.uninstall.COMPLETE).read_bytes() == complete
    assert not (saved.root / online.uninstall.STARTED).exists() and not saved.path.exists()
    with pytest.raises(FileNotFoundError):
        online.continue_finish(saved.path)
    assert saved.state['calls'] == ['payload-verified', 'preserve']


@pytest.mark.parametrize('change', ['operation', 'phase', 'kind', 'root', 'target', 'started', 'complete',
                                  'version', 'revision', 'delivery', 'new-folder', 'new-selection',
                                  'journal', 'refresh-request', 'active', 'running', 'instances',
                                  'task', 'launcher', 'handoff', 'uninstall', 'qualification', 'payload'])
def test_explicit_finish_refuses_unproven_or_changed_operations(finished_repair, monkeypatch, change):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = finished_repair
    value = dict(saved.request)
    if change in {'operation', 'phase', 'kind', 'root', 'target'}:
        value[change] = 'changed'
        saved.path.write_text(json.dumps(value))
    elif change == 'started':
        (saved.root / online.uninstall.STARTED).write_text(json.dumps({**saved.started, 'id': 'd' * 32}))
    elif change == 'complete':
        (saved.root / online.uninstall.COMPLETE).write_text(json.dumps({**online._complete(value), 'revision': 'd' * 40}))
    elif change in {'version', 'revision', 'delivery'}: saved.state['current'][change] = 'changed'
    elif change == 'new-folder': (saved.root / 'new').mkdir()
    elif change == 'new-selection': (saved.root / 'new.json').write_text('{}')
    elif change == 'journal': (saved.services / refresh.JOURNAL).write_text('{}')
    elif change == 'refresh-request': (saved.services / refresh.REQUEST).write_text('{}')
    elif change == 'active': monkeypatch.setattr(generations, 'active', lambda home: {'version': '3.0.0'})
    elif change == 'running': saved.state['observation']['state'] = 4
    elif change == 'instances': saved.state['observation']['instances'] = 1
    elif change == 'task': saved.state['spec'] = SimpleNamespace(registration_id='d' * 32)
    elif change == 'launcher': saved.owner.launcher = saved.root / 'other'
    elif change == 'handoff': saved.state['handoff'] = True
    elif change == 'uninstall': monkeypatch.setattr(online.uninstall, 'unfinished', lambda root: True)
    elif change == 'qualification':
        def refused(home): raise ValueError('Qualification changed')
        monkeypatch.setattr(online.payload, 'record', refused)
    elif change == 'payload':
        def refused(root): raise ValueError('Payload bytes changed')
        monkeypatch.setattr(online.payload, 'runtime', refused)
    before = {p: p.read_bytes() for p in (saved.path, saved.root / online.uninstall.STARTED,
                                          saved.root / online.uninstall.COMPLETE)}
    with pytest.raises((OSError, ValueError)):
        online.continue_finish(saved.path)
    assert 'preserve' not in saved.state['calls']
    assert {p: p.read_bytes() for p in before} == before


def test_explicit_finish_retains_operation_if_shell_version_cannot_confirm(finished_repair, monkeypatch):
    from amplifier_web import windows_consumer_shell as shell
    saved = finished_repair
    before = saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()
    def refused(*args, **kwargs): raise ValueError('Version result unknown')
    monkeypatch.setattr(shell, 'preserve', refused)
    with pytest.raises(ValueError, match='unknown'):
        online.continue_finish(saved.path)
    assert (saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()) == before


def test_explicit_finish_rechecks_owned_stopped_task_before_settling(finished_repair, monkeypatch):
    from amplifier_web import windows_consumer_shell as shell
    saved = finished_repair
    def changed(*args, **kwargs): saved.state['observation']['state'] = 4
    monkeypatch.setattr(shell, 'preserve', changed)
    with pytest.raises(ValueError, match='remain stopped'):
        online.continue_finish(saved.path)
    assert saved.path.exists() and (saved.root / online.uninstall.STARTED).exists()


def test_continuation_is_an_explicit_cli_choice(finished_repair, monkeypatch, capsys):
    saved = finished_repair
    monkeypatch.setattr(online, '_effect', lambda *args: pytest.fail('no replay'))
    assert online.main(['--request', str(saved.path), '--continue-finish']) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['continued'] is True and result['status'] == 'installed'


@pytest.mark.asyncio
async def test_completed_payload_does_not_authorize_an_ordinary_setup_retry(finished_repair, monkeypatch):
    saved = finished_repair
    monkeypatch.setattr(online, '_verified', lambda value: pytest.fail('no new selection or staging'))
    before = saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()
    result = await online.run(saved.request)
    assert result['status'] == 'unknown' and saved.state['calls'] == []
    assert (saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()) == before


def test_explicit_finish_keeps_a_closed_historical_launcher_request(finished_repair):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = finished_repair
    path = saved.services / refresh.REQUEST
    raw = json.dumps({'schema': 1, 'status': 'closed', 'result': 'refreshed', 'id': 'd' * 32}).encode()
    path.write_bytes(raw)
    assert online.continue_finish(saved.path)['continued'] is True
    assert path.read_bytes() == raw
