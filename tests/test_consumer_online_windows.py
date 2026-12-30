"""Online lifecycle and temporary native launcher files; no installed app is touched."""
from contextlib import contextmanager, nullcontext
import asyncio
import hashlib
import json
import os
from pathlib import Path
import shutil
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
                if type(limit) is not int or not 0 <= limit <= 1024 * 1024:
                    raise ValueError('private-file read limit must be between zero and 1 MiB')
                value = (path / name).read_bytes()
                if len(value) > limit:
                    raise ValueError('Windows private file exceeds read limit')
                return value
            def publish_private(self, name, value, *, replace=False):
                if not isinstance(value, bytes) or len(value) > 1024 * 1024:
                    raise ValueError('private-file publication requires at most 1 MiB of bytes')
                with (path / name).open('wb' if replace else 'xb') as output:
                    output.write(value)
                published.append((path, name, value, replace))
            @contextmanager
            def open_payload(self, name):
                with (path / name).open('rb') as stream:
                    yield stream
            def publish_payload(self, name, stream, *, size, sha256):
                digest = hashlib.sha256()
                chunks, total = [], 0
                while chunk := stream.read(65536):
                    chunks.append(chunk); total += len(chunk); digest.update(chunk)
                    if total > size:
                        raise ValueError('Payload exceeds its exact size')
                if total != size or digest.hexdigest() != sha256:
                    raise ValueError('Payload differs from its exact inventory')
                with (path / name).open('xb') as output:
                    output.write(b''.join(chunks))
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
def selected(tmp_path, request):
    source = tmp_path / 'selected'
    delivery = make_payload(source, '2.0.0', 'b' * 40, target=getattr(request, 'param', 'windows-x86_64'))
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
            'version': '2.0.0', 'revision': 'b' * 40, 'target': delivery['target'],
            'channel': 'preview', 'delivery': delivery, 'yes': True, 'repair': True,
            'noOpen': True, 'startup': False}


@pytest.fixture
def native_update(tmp_path, monkeypatch, private):
    from amplifier_web import windows_consumer_desktop as desktop, windows_launcher_refresh as refresh
    from amplifier_web import application_retention, installation_health, release_channel_settings, release_channels
    from amplifier_web import windows_removal
    from tests.test_windows_consumer_desktop import request as desktop_request, complete
    from tests.test_release_channels import recipe, artifact
    initial_owner, record_owner, program_owner = online._initial, online.payload.record, online._native_program
    root = tmp_path / 'installed'; root.mkdir()
    (root / 'app/config/services').mkdir(parents=True)
    (root / 'temp').mkdir()
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: [])
    held_folders = []
    @contextmanager
    def folder(path):
        path = Path(path)
        if path.is_symlink():
            raise ValueError('The private folder is redirected')
        class Owned:
            def names(self):
                return sorted(item.name for item in path.iterdir())
            def identity(self, name):
                item = (path / name).stat()
                return [item.st_dev, item.st_ino, 0, 0, 0]
            @contextmanager
            def child(self, name, *, expected):
                if self.identity(name) != expected or (path / name).is_symlink():
                    raise ValueError('The retained child directory changed')
                held_folders.append(path / name)
                try:
                    with folder(path / name) as child:
                        yield child
                    if self.identity(name) != expected:
                        raise ValueError('The retained child directory changed')
                finally:
                    held_folders.remove(path / name)
            def remove(self, names, *, expected_folders=None):
                for name in names:
                    assert expected_folders is None or self.identity(name) == expected_folders[name]
                    shutil.rmtree(path / name)
                return {'leftCount': 0}
        yield Owned()
    monkeypatch.setattr(windows_removal, 'folder', folder)
    previous_root = tmp_path / 'old-source'; previous_root.mkdir()
    previous = desktop_request(previous_root)
    desktop.install(root, previous); complete(root, previous)
    complete_raw = (root / online.uninstall.COMPLETE).read_bytes()
    next_root = tmp_path / 'new-source'; next_root.mkdir()
    incoming = desktop_request(next_root, version='1.2.4')
    installer = tmp_path / 'AmplifierSetup.exe'; installer.write_bytes(b'exact final installer')
    old = {**recipe('2.0.0', 10), 'revision': 'b' * 40, 'target': 'windows-x86_64'}
    selected_recipe = {**old, 'schemaVersion': 2, 'sequence': 11, 'native': {
        'product': 'amplifier-client-windows', 'packageKind': 'windows-inno-complete-installer',
        **{key: incoming['desktopSelection'][key] for key in ('version', 'source', 'manifestSha256')},
        'installer': artifact('AmplifierSetup.exe', installer.read_bytes())}}
    current = {'version': '2.0.0', 'revision': 'b' * 40, 'delivery': release_channels.delivery({'recipe': old}),
               'bootstrap': str(root / 'host/python'), 'installation': {'digest': 'original host'}}
    (root / online.payload.RECEIPT).write_text(json.dumps({'kind': online.payload.KIND, **current}))
    (root / online.payload.QUALIFICATION).write_bytes(b'original host qualification')
    protected = {}
    for relative in [online.payload.RECEIPT, online.payload.QUALIFICATION, 'app/history', 'app/held-input',
                     'app/settings', 'app/config/tls.crt', 'app/remote-view', 'app/in-progress-work']:
        path = root / relative
        if not path.exists(): path.write_bytes(('unchanged ' + relative).encode())
        protected[path] = path.read_bytes()
    run = {'pid': 713, 'created': 'original-birth', 'run': 'a' * 32}
    spec = SimpleNamespace(registration_id='owned-task')
    task = {'xml': 'exact owned task XML', 'state': 4, 'instances': 1}
    owner = SimpleNamespace(spec=spec, launcher=root / 'host/python', run=lambda: dict(run),
                            handoff_in_flight=lambda: False)
    monkeypatch.setattr(refresh, 'TaskService', lambda home: owner)
    monkeypatch.setattr(refresh, '_lock', lambda home: nullcontext())
    monkeypatch.setattr(refresh, 'read_json', lambda *args: None)
    monkeypatch.setattr(refresh, 'unfinished', lambda home: None)
    monkeypatch.setattr(service, '_read', lambda home: (dict(task), spec))
    monkeypatch.setattr(online.payload, 'record', lambda home: dict(current))
    monkeypatch.setattr(generations, 'active', lambda home: None)
    monkeypatch.setattr(generations, 'binding_bytes', lambda home: None)
    monkeypatch.setattr(release_channel_settings, 'read_saved', lambda home: 'recommended')
    async def health(home, **options):
        return {'ok': True, 'processVerified': True, **run}
    monkeypatch.setattr(installation_health, 'status', health)
    monkeypatch.setattr(online, '_native_program', lambda *args: root / 'host/python/python.exe')
    def forbidden(*args, **kwargs):
        pytest.fail('Native maintenance must not stage, replace, stop, start, or reopen the host')
    monkeypatch.setattr(online, '_verified', forbidden)
    monkeypatch.setattr(online, '_initial', forbidden)
    monkeypatch.setattr(online.upgrade, 'maintain', forbidden)
    monkeypatch.setattr(service, 'command', forbidden)
    monkeypatch.setattr(consumer, 'launch', forbidden)
    children = []
    async def child(actual_root, python, value, phase):
        assert actual_root == root and phase == 'finish'
        children.append(value['operation'])
        saved = {**value, 'phase': phase}
        online._write(root, 'temp/online-' + value['operation'] + '-finish.json', saved)
        return await online._effect(saved)
    monkeypatch.setattr(online, '_child', child)
    value = {'schemaVersion': 1, 'action': 'install', 'nativeOnly': True, 'destination': str(root),
             'delivery': release_channels.delivery({'recipe': selected_recipe}), 'version': '2.0.0',
             'revision': 'b' * 40, 'target': 'windows-x86_64', 'channel': 'recommended',
             'windowsDesktop': incoming['windowsDesktop'], 'nativeInstaller': str(installer),
             'operation': 'e' * 32, 'yes': True}
    return SimpleNamespace(root=root, value=value, original=complete_raw, protected=protected, current=current,
        old=previous, incoming=incoming, task=task, run=run, owner=owner, children=children,
        held_folders=held_folders, initial_owner=initial_owner, record_owner=record_owner, program_owner=program_owner,
        path=root / 'temp' / ('online-' + value['operation'] + '-finish.json'))


@pytest.fixture
def native_stage(native_update, monkeypatch):
    t = native_update
    t.extracted = Path(t.value['windowsDesktop']['directory'])
    t.source = t.root / 'temp' / ('native-' + t.value['operation']) / 'source'
    t.value['windowsDesktop'] = {**t.value['windowsDesktop'], 'directory': str(t.source)}
    t.stage_request = t.root / online._native_stage_name(t.value)
    t.extract_calls = []
    def extract(argv, **options):
        t.extract_calls.append(argv)
        assert argv == [t.value['nativeInstaller'], '/VERYSILENT', '/SUPPRESSMSGBOXES', '/SP-',
                        '/NORESTART', '/NATIVESTAGE=' + str(t.source)]
        assert options['cwd'] == str(t.source.parent)
        assert options['stdout'] == options['stderr'] == online.subprocess.DEVNULL
        assert options['env']['NoDefaultCurrentDirectoryInExePath'] == '1'
        assert t.source in t.held_folders
        saved = json.loads(t.stage_request.read_bytes())
        assert saved['phase'] == 'extracting' and saved['request'] == t.value
        assert not (t.root / online.uninstall.STARTED).exists()
        assert (t.root / online.uninstall.COMPLETE).read_bytes() == t.original
        shutil.copytree(t.extracted, t.source, dirs_exist_ok=True)
        return SimpleNamespace(returncode=0)
    t.extract = extract
    monkeypatch.setattr(online.subprocess, 'run', extract)
    return t


@pytest.fixture
async def complete_native_stage(native_stage, selected, monkeypatch):
    from amplifier_web import consumer_online, consumer_updates, windows_read_files
    from tests.test_windows_packaged_host import rows
    from tests.test_windows_consumer_desktop import complete_receipt
    t = native_stage
    source, delivery, manifest = selected
    args = SimpleNamespace(repair=False, adopt_existing=False, make_shared_private=False,
                           no_open=True, no_start=True)
    prepared = {'version': '2.0.0', 'source': 'b' * 40, 'target': delivery['target'],
                'directory': str(source)}
    request = consumer_online._install_request(args, t.root,
        {'completeHost': delivery, 'channel': 'recommended'}, source, prepared)
    # Use the complete reader and original receipt writer, not a synthesized
    # composed baseline. Only native ACL/process execution is substituted here.
    (t.root / online.payload.RECEIPT).unlink()
    t.initial_owner(t.root, source, request['delivery'], manifest, request)
    monkeypatch.setattr(windows_read_files, 'open_file', lambda path: open(path, 'rb'))
    runtime = online.payload.runtime(t.root)
    async def probe(*argv, **options):
        code = argv[argv.index('-c') + 1]
        if code == consumer_updates.components.GRAPH_PROBE:
            return json.dumps(rows(runtime))
        from amplifier_web.app_updates import PROBE
        assert code == PROBE
        flags = {name: True for name in ('ok', 'isolated', 'packageInEnvironment', 'frontendPresent',
                                        'loginAvailable', 'workerImportsAvailable')}
        return 'AMPLIFIER_UPDATE_PROBE=' + json.dumps({**flags, 'stage': 'complete', 'version': '2.0.0'})
    checked = await consumer_updates.qualify_runtime(runtime, run=probe)
    receipt = online.payload.read(t.root)
    proof = {'schema': 2, 'receiptDigest': online.payload._digest(receipt),
             'installation': generations.bootstrap_identity(t.root / 'host/python'),
             'qualification': {**checked, 'consumerBundle': receipt['delivery'],
                               'version': receipt['version'], 'revision': receipt['revision']}}
    (t.root / online.payload.QUALIFICATION).write_text(json.dumps(proof))
    monkeypatch.setattr(online.payload, 'record', t.record_owner)
    monkeypatch.setattr(online, '_native_program', t.program_owner)
    monkeypatch.setattr(online, 'sys', SimpleNamespace(prefix=str(t.root / 'host/python')))
    monkeypatch.setattr(online, '__file__', str(t.root / 'host/python/Lib/site-packages/amplifier_web/consumer_online_windows.py'))
    t.value['delivery'] = request['delivery']
    t.value['nativeInstallerReceipt'] = complete_receipt(
        {**t.value, 'desktopSelection': t.incoming['desktopSelection']}, Path(t.value['nativeInstaller']))
    t.current = online.payload.record(t.root / 'app')
    assert 'recipe' not in t.current['delivery'] and 'recipe' not in t.current['consumerBundle']
    t.protected.update({path: path.read_bytes() for path in t.protected})
    t.protected.update({path: path.read_bytes() for path in (t.root / 'host').rglob('*') if path.is_file()})
    return t


async def test_complete_initial_native_update_keeps_real_zip_receipt_and_running_host(complete_native_stage):
    from amplifier_web import windows_consumer_desktop as desktop
    t = complete_native_stage
    ready = await online.stage_native(t.value)
    assert ready['readyToExit'] is True and ready['desktop'] == t.incoming['desktopSelection']
    raw = t.stage_request.read_bytes()
    assert ready['requestSha256'] == hashlib.sha256(raw).hexdigest()
    assert json.loads(raw)['request']['nativeInstallerReceipt'] == t.value['nativeInstallerReceipt']
    assert (await online.observe_native_update(t.root / 'app', t.value['operation']))['readyToExit'] is True
    result = await online.run(t.value)
    assert result['installationComplete'] is True and result['hostUnchanged'] is True
    assert result['desktop'] == t.incoming['desktopSelection'] and result['hostRun'] == t.run
    assert 'releaseSelection' not in result
    assert 'releaseSelection' not in desktop.installed_record(t.root)
    assert online.read_native_update_completion(t.root / 'app', t.value['operation'])['recipe'] is None
    assert online.verify_native_update_completion(t.root / 'app', t.value['operation'])['installationComplete'] is True
    assert t.stage_request.read_bytes() == raw
    assert {path: path.read_bytes() for path in t.protected} == t.protected
    assert len(t.extract_calls) == len(t.children) == 1


@pytest.mark.parametrize('changed', ['archive', 'manifest', 'version', 'source', 'target', 'qualification', 'app-bytes', 'runtime-bytes',
    'native-source', 'native-manifest', 'installer', 'task', 'run', 'pointer', 'channel', 'handoff', 'floor'])
async def test_complete_native_refuses_changed_identity_before_replacement(complete_native_stage, monkeypatch, changed):
    from amplifier_web import release_channel_settings
    t = complete_native_stage
    receipt = t.value['nativeInstallerReceipt']
    if changed == 'archive':
        t.value['delivery']['sha256'] = receipt['host']['sha256'] = 'e' * 64
    elif changed == 'manifest':
        t.value['delivery']['manifestSha256'] = receipt['host']['manifestSha256'] = 'f' * 64
    elif changed == 'version':
        t.value['version'] = receipt['version'] = receipt['host']['version'] = '3.0.0'
        t.value['delivery']['url'] = t.value['delivery']['url'].replace('2.0.0', '3.0.0')
    elif changed == 'source':
        t.value['revision'] = receipt['source'] = receipt['host']['source'] = 'f' * 40
    elif changed == 'target': receipt['host']['target'] = 'windows-aarch64'
    elif changed == 'qualification':
        path = t.root / online.payload.QUALIFICATION
        value = json.loads(path.read_bytes()); value['receiptDigest'] = 'f' * 64
        path.write_text(json.dumps(value))
    elif changed == 'app-bytes':
        (t.root / 'host/python/Lib/site-packages/amplifier_web/release-source.json').write_bytes(b'changed app')
    elif changed == 'runtime-bytes': (t.root / 'host/python/python.exe').write_bytes(b'changed runtime')
    elif changed == 'native-source': receipt['desktop']['source'] = 'f' * 40
    elif changed == 'native-manifest': receipt['desktop']['manifestSha256'] = 'f' * 64
    elif changed == 'installer': Path(t.value['nativeInstaller']).write_bytes(b'changed installer')
    elif changed == 'task': t.task['state'] = 3
    elif changed == 'run': t.owner.run = lambda: None
    elif changed == 'pointer':
        monkeypatch.setattr(generations, 'active', lambda home: {'bootstrap': {'digest': 'foreign'}})
    elif changed == 'channel': monkeypatch.setattr(release_channel_settings, 'read_saved', lambda home: 'preview')
    elif changed == 'handoff': t.owner.handoff_in_flight = lambda: True
    else:
        path = t.root / online.uninstall.COMPLETE
        value = json.loads(path.read_bytes())
        value['desktop']['releaseSelection'] = {'sequence': 17, 'recipeSha256': 'f' * 64}
        path.write_text(json.dumps(value))
    before = {path: path.read_bytes() for path in t.protected}
    complete = (t.root / online.uninstall.COMPLETE).read_bytes()
    # A changed native source stamp can only be discovered after its original
    # extraction; its failure is retained, never represented as ready.
    if changed == 'native-source':
        with pytest.raises(ValueError): await online.stage_native(t.value)
        assert len(t.extract_calls) == 1
        assert json.loads(t.stage_request.read_bytes())['phase'] == 'failed'
    else:
        with pytest.raises(ValueError): await online.stage_native(t.value)
        assert not t.extract_calls and not t.stage_request.exists()
    assert not t.children and not (t.root / online.uninstall.STARTED).exists()
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == complete
    assert {path: path.read_bytes() for path in before} == before


async def test_complete_native_failed_original_is_not_reextracted(complete_native_stage, monkeypatch):
    t = complete_native_stage
    calls = []
    async def failed(installer, source):
        calls.append((installer, source))
        return 1
    monkeypatch.setattr(online, '_native_extract', failed)
    with pytest.raises(ValueError, match='extractor did not finish'):
        await online.stage_native(t.value)
    raw = t.stage_request.read_bytes()
    assert json.loads(raw)['phase'] == 'failed'
    result = await online.stage_native(t.value)
    assert result['readyToExit'] is False and result['status'] == 'failed'
    assert len(calls) == 1 and t.stage_request.read_bytes() == raw
    assert not t.children and not (t.root / online.uninstall.STARTED).exists()
    assert {path: path.read_bytes() for path in t.protected} == t.protected


async def test_native_stage_verifies_before_exit_and_reuses_exact_ready_result(native_stage, monkeypatch):
    from amplifier_web import application_retention, windows_consumer_desktop as desktop
    t = native_stage
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: ['still-running-native'])
    ready = await online.stage_native(t.value)
    assert ready['status'] == 'native-ready' and ready['readyToExit'] is True
    assert ready['hostRun'] == t.run and ready['desktop'] == t.incoming['desktopSelection']
    assert desktop.installed(t.root) == t.old['desktopSelection']
    assert not t.children and not t.path.exists() and not (t.root / online.uninstall.STARTED).exists()
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert (await online.stage_native(t.value)) == ready
    assert len(t.extract_calls) == 1
    with pytest.raises(ValueError, match='Quit Amplifier'):
        await online.run(t.value)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: [])
    installed = await online.run(t.value)
    assert installed['status'] == 'installed' and installed['hostRun'] == ready['hostRun']
    assert desktop.installed(t.root) == ready['desktop']
    assert t.source.exists() and t.stage_request.exists() and t.path.exists()
    assert {p: p.read_bytes() for p in t.protected} == t.protected


async def test_native_stage_accepts_only_the_exact_download_already_in_operation_folder(native_stage):
    t = native_stage
    t.source.parent.mkdir()
    installer = t.source.parent / 'installer.exe'
    shutil.copyfile(t.value['nativeInstaller'], installer)
    t.value['nativeInstaller'] = str(installer)
    assert (await online.stage_native(t.value))['readyToExit'] is True
    assert installer.exists() and len(t.extract_calls) == 1


@pytest.mark.parametrize('failure', ['exit', 'lost-result', 'foreign-file', 'directory-link', 'host-change'])
async def test_native_stage_failure_keeps_original_inputs_without_extraction_replay(native_stage, monkeypatch, failure):
    t = native_stage
    def extract(argv, **options):
        result = t.extract(argv, **options)
        if failure == 'exit': return SimpleNamespace(returncode=7)
        if failure == 'lost-result': raise OSError('synthetic lost extractor result')
        if failure == 'foreign-file': (t.source / 'foreign.txt').write_text('not selected')
        if failure == 'directory-link': (t.source / 'linked').symlink_to(t.extracted, target_is_directory=True)
        if failure == 'host-change': t.run['pid'] += 1
        return result
    monkeypatch.setattr(online.subprocess, 'run', extract)
    with pytest.raises((OSError, ValueError)):
        await online.stage_native(t.value)
    saved = json.loads(t.stage_request.read_bytes())
    assert saved['phase'] == ('extracting' if failure == 'lost-result' else 'failed')
    again = await online.stage_native(t.value)
    assert again['readyToExit'] is False and again['requestRetained'] is True
    assert again['status'] == ('unknown' if failure == 'lost-result' else 'failed')
    assert len(t.extract_calls) == 1 and not t.children and t.source.exists()
    assert not (t.root / online.uninstall.STARTED).exists()
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == t.original
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('change', ['request', 'source-identity', 'source-parent-link',
                                  'host-run', 'source-bytes', 'installer'])
async def test_native_ready_stage_rechecks_before_exit_or_replacement(native_stage, change):
    t = native_stage
    await online.stage_native(t.value)
    if change == 'request': t.value['channel'] = 'preview'
    elif change == 'source-identity':
        t.source.rename(t.source.with_name('retained-original'))
        shutil.copytree(t.extracted, t.source)
    elif change == 'source-parent-link':
        original = t.root.parent / 'retained-operation'
        t.source.parent.rename(original)
        t.source.parent.symlink_to(original, target_is_directory=True)
    elif change == 'host-run': t.run['pid'] += 1
    elif change == 'source-bytes': (t.source / 'Amplifier.exe').write_bytes(b'changed selected bytes')
    elif change == 'installer': Path(t.value['nativeInstaller']).write_bytes(b'changed installer')
    with pytest.raises(ValueError): await online.stage_native(t.value)
    with pytest.raises(ValueError): await online.run(t.value)
    assert len(t.extract_calls) == 1 and not t.children
    assert not (t.root / online.uninstall.STARTED).exists()
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == t.original


@pytest.mark.parametrize('change', ['outside-source', 'other-operation', 'preexisting-source',
                                  'foreign-stage-file', 'installer', 'headless'])
async def test_native_extraction_preflight_refuses_before_launch(native_stage, change):
    t = native_stage
    if change == 'outside-source': t.value['windowsDesktop']['directory'] = str(t.extracted)
    elif change == 'other-operation': t.value['operation'] = 'f' * 32
    elif change == 'preexisting-source': t.source.mkdir(parents=True)
    elif change == 'foreign-stage-file':
        t.source.parent.mkdir(); (t.source.parent / 'keep').write_text('owned elsewhere')
    elif change == 'installer': Path(t.value['nativeInstaller']).write_bytes(b'wrong installer')
    elif change == 'headless':
        complete = json.loads(t.original); complete.pop('desktop')
        (t.root / online.uninstall.COMPLETE).write_bytes(online._json(complete))
    with pytest.raises(ValueError): await online.stage_native(t.value)
    assert not t.extract_calls and not t.stage_request.exists() and not t.children
    assert not (t.root / online.uninstall.STARTED).exists()


@pytest.mark.parametrize('sequence', [11, 12])
async def test_native_stage_rejects_changed_same_or_older_release_order_before_extraction(native_stage, sequence):
    t = native_stage
    complete = json.loads(t.original)
    complete['desktop']['releaseSelection'] = {'sequence': sequence, 'recipeSha256': 'f' * 64}
    (t.root / online.uninstall.COMPLETE).write_bytes(online._json(complete))
    # The candidate's native version is newer, but its recipe is sequence 11.
    with pytest.raises(ValueError, match='older or changed its accepted sequence'):
        await online.stage_native(t.value)
    assert not t.extract_calls and not t.source.exists() and not t.stage_request.exists()
    assert not (t.root / online.uninstall.STARTED).exists()
    assert json.loads((t.root / online.uninstall.COMPLETE).read_bytes()) == complete


async def test_native_extraction_requires_existing_private_installer_parent(native_stage, monkeypatch):
    t = native_stage
    original = windows_files.directory
    @contextmanager
    def directory(path, *, owned_root, create=False):
        if Path(path) == Path(t.value['nativeInstaller']).parent:
            assert Path(owned_root) == Path(path) and create is False
            raise PermissionError('synthetic other-account writable installer directory')
        with original(path, owned_root=owned_root, create=create) as owner:
            yield owner
    monkeypatch.setattr(windows_files, 'directory', directory)
    with pytest.raises(PermissionError): await online.stage_native(t.value)
    assert not t.extract_calls and not t.stage_request.exists() and not t.source.exists()


async def test_native_unknown_result_observation_does_not_require_missing_extractor(native_stage, monkeypatch):
    t = native_stage
    parent = t.root.parent / 'retained-download'; parent.mkdir()
    installer = parent / 'installer.exe'
    shutil.copyfile(t.value['nativeInstaller'], installer)
    t.value['nativeInstaller'] = str(installer)
    def unknown(argv, **options):
        t.extract(argv, **options)
        raise OSError('synthetic lost result')
    monkeypatch.setattr(online.subprocess, 'run', unknown)
    with pytest.raises(OSError): await online.stage_native(t.value)
    installer.unlink(); parent.rmdir()
    assert (await online.stage_native(t.value))['status'] == 'unknown'
    assert len(t.extract_calls) == 1 and t.source.exists()


async def test_native_extraction_cancellation_keeps_folder_held_until_original_exit(native_stage, monkeypatch):
    import threading
    t = native_stage
    entered, finish = threading.Event(), threading.Event()
    def extract(argv, **options):
        result = t.extract(argv, **options)
        entered.set()
        assert finish.wait(5), 'fixture did not release its one original extractor'
        assert t.source in t.held_folders
        return result
    monkeypatch.setattr(online.subprocess, 'run', extract)
    pending = asyncio.create_task(online.stage_native(t.value))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done() and t.source in t.held_folders
        pending.cancel()
        await asyncio.sleep(0)
        assert not pending.done() and t.source in t.held_folders
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError): await pending
    assert t.held_folders == []
    assert json.loads(t.stage_request.read_bytes())['phase'] == 'extracting'
    assert (await online.stage_native(t.value))['readyToExit'] is False
    assert len(t.extract_calls) == 1 and not (t.root / online.uninstall.STARTED).exists()


async def test_native_only_replacement_keeps_running_host_and_original_completion_fields(native_update):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    original = {**json.loads(t.original), 'version': '1.9.0', 'revision': 'c' * 40,
                'startup': False, 'futureSetupField': {'original': 'keep'}}
    t.original = online._json(original)
    (t.root / online.uninstall.COMPLETE).write_bytes(t.original)
    result = await online.run(t.value)
    assert result['status'] == 'installed' and result['nativeOnly'] and result['hostUnchanged']
    assert result['hostRun'] == t.run and result['desktop'] == t.incoming['desktopSelection']
    assert desktop.installed(t.root) == t.incoming['desktopSelection']
    before = json.loads(t.original)
    assert json.loads((t.root / online.uninstall.COMPLETE).read_bytes()) == {
        **before, 'desktop': {**t.incoming['desktopSelection'], 'releaseSelection': result['releaseSelection']}}
    assert result['releaseSelection'] == desktop.release_selection(t.value['delivery']['recipe'])
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert not (t.root / 'new').exists() and not (t.root / 'new.json').exists()
    assert not (t.root / online.uninstall.STARTED).exists()
    assert json.loads(t.path.read_bytes())['nativePhase'] == 'complete'
    assert t.children == ['e' * 32]
    assert (await online.run(t.value))['status'] == 'unknown'
    assert t.children == ['e' * 32]  # A lost response never creates another operation.
    observed = await online._native_finish(t.path)
    assert observed['requestSha256'] == result['requestSha256']


@pytest.mark.parametrize('change', ['stopped', 'task', 'health', 'host', 'channel', 'journal',
                                  'headless', 'live-native', 'installer', 'native-source', 'lower-sequence'])
async def test_native_only_refusal_precedes_marker_and_host_effects(native_update, monkeypatch, change):
    from amplifier_web import installation_health, application_retention, release_channel_settings
    from amplifier_web import windows_launcher_refresh as refresh
    t = native_update
    if change == 'stopped': t.task.update(state=3, instances=0)
    elif change == 'task': t.owner.spec = SimpleNamespace(registration_id='other task')
    elif change == 'health':
        async def wrong(*a, **k): return {'ok': True, 'processVerified': True, 'pid': 999, 'created': 'other'}
        monkeypatch.setattr(installation_health, 'status', wrong)
    elif change == 'host': t.current['revision'] = 'f' * 40
    elif change == 'channel': monkeypatch.setattr(release_channel_settings, 'read_saved', lambda home: 'preview')
    elif change == 'journal': monkeypatch.setattr(refresh, 'unfinished', lambda home: {'done': False})
    elif change == 'headless':
        saved = json.loads(t.original); saved.pop('desktop')
        (t.root / online.uninstall.COMPLETE).write_text(json.dumps(saved))
    elif change == 'live-native': monkeypatch.setattr(application_retention, 'process_references', lambda paths: [713])
    elif change == 'installer': Path(t.value['nativeInstaller']).write_bytes(b'changed installer')
    elif change == 'native-source': t.value['delivery']['recipe']['native']['source'] = 'f' * 40
    else: t.value['delivery']['recipe']['sequence'] = 9
    before = (t.root / online.uninstall.COMPLETE).read_bytes()
    with pytest.raises(ValueError): await online.run(t.value)
    assert not t.children and not (t.root / online.uninstall.STARTED).exists() and not t.path.exists()
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == before
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('boundary', ['remove', 'copy', 'receipt'])
async def test_native_only_interruption_resumes_exact_phase_without_host_restart(native_update, monkeypatch, boundary):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    remove, install, set_record = desktop.remove_previous, desktop.install, online.upgrade._set
    if boundary == 'remove':
        def interrupted(root, raw, selected):
            (root / desktop.FOLDER / 'library.dll').unlink()
            raise OSError('lost removal result')
        monkeypatch.setattr(desktop, 'remove_previous', interrupted)
    elif boundary == 'copy':
        def interrupted(root, request, **options):
            dest = root / desktop.FOLDER; dest.mkdir()
            shutil.copyfile(Path(request['windowsDesktop']['directory']) / 'Amplifier.exe', dest / 'Amplifier.exe')
            raise OSError('lost copy result')
        monkeypatch.setattr(desktop, 'install', interrupted)
    else:
        def interrupted(root, name, expected, content):
            set_record(root, name, expected, content)
            if name == online.uninstall.COMPLETE: raise OSError('lost completion result')
        monkeypatch.setattr(online.upgrade, '_set', interrupted)
    with pytest.raises(OSError): await online.run(t.value)
    original = t.path.read_bytes()
    phase = json.loads(original)['nativePhase']
    assert phase == ('remove' if boundary == 'remove' else 'copy')
    assert (await online.run(t.value))['status'] == 'unknown' and t.path.read_bytes() == original
    assert len(t.children) == 1 and {p: p.read_bytes() for p in t.protected} == t.protected
    monkeypatch.setattr(desktop, 'remove_previous', remove)
    monkeypatch.setattr(desktop, 'install', install)
    monkeypatch.setattr(online.upgrade, '_set', set_record)
    result = await online._native_finish(t.path)
    assert result['hostUnchanged'] and json.loads(t.path.read_bytes())['nativePhase'] == 'complete'
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert len(t.children) == 1 and not (t.root / online.uninstall.STARTED).exists()


async def test_native_only_saved_finish_refuses_host_run_change(native_update, monkeypatch):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    def interrupted(*args): raise OSError('interrupted before removal')
    monkeypatch.setattr(desktop, 'remove_previous', interrupted)
    with pytest.raises(OSError): await online.run(t.value)
    before = t.path.read_bytes(), (t.root / online.uninstall.COMPLETE).read_bytes()
    t.run['pid'] = 999
    with pytest.raises(ValueError, match='saved host'): await online._native_finish(t.path)
    assert before == (t.path.read_bytes(), (t.root / online.uninstall.COMPLETE).read_bytes())
    assert len(t.children) == 1 and {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('field,value', [('nativeOnly', False), ('yes', False), ('operation', 'other'),
                                      ('startup', True), ('action', 'plan')])
async def test_native_only_mode_is_closed_before_discovery(native_update, field, value):
    t = native_update
    with pytest.raises(ValueError): await online.run({**t.value, field: value})
    assert not t.children and not (t.root / online.uninstall.STARTED).exists()


@pytest.mark.parametrize('sequence,changed_source', [(11, False), (11, True), (12, True)])
async def test_native_only_retains_sequence_against_later_same_version_native_rollback(
        native_update, sequence, changed_source):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    t.value['delivery']['recipe']['sequence'] = 12
    result = await online.run(t.value)
    assert result['releaseSelection']['sequence'] == 12
    before = {p: p.read_bytes() for p in (t.root / desktop.FOLDER).iterdir()}
    complete = (t.root / online.uninstall.COMPLETE).read_bytes()
    older = json.loads(json.dumps(t.value))
    older['operation'] = 'd' * 32
    older['delivery']['recipe']['sequence'] = sequence
    if changed_source: older['delivery']['recipe']['native']['source'] = 'f' * 40
    with pytest.raises(ValueError, match='older or changed'): await online.run(older)
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == complete
    assert {p: p.read_bytes() for p in before} == before
    assert len(t.children) == 1 and not (t.root / online.uninstall.STARTED).exists()
    assert {p: p.read_bytes() for p in t.protected} == t.protected


async def test_native_only_floor_survives_full_offline_repair_completion(native_update, monkeypatch):
    from amplifier_web import windows_consumer_desktop as desktop, windows_consumer_shell as shell
    t = native_update
    result = await online.run(t.value)
    original_recipe = t.current['delivery']  # The embedded host selection has no native installer hash.
    request = {**t.incoming, 'root': str(t.root), 'kind': 'consumer', 'delivery': original_recipe,
               'operation': 'd' * 32}
    monkeypatch.setattr(shell, 'preserve', lambda *a, **k: None)
    online._finish_entries(t.root, request)
    assert desktop.installed(t.root) == t.incoming['desktopSelection']
    assert desktop.installed_record(t.root)['releaseSelection'] == result['releaseSelection']
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('change', ['run', 'pointer', 'channel', 'receipt', 'task', 'handoff'])
async def test_native_only_host_change_during_copy_keeps_unfinished_original(native_update, monkeypatch, change):
    from amplifier_web import windows_consumer_desktop as desktop, release_channel_settings
    t = native_update
    install = desktop.install
    def changed(root, request, **options):
        install(root, request, **options)
        if change == 'run': t.run['created'] = 'other birth'
        elif change == 'pointer': monkeypatch.setattr(generations, 'binding_bytes', lambda home: b'new selection')
        elif change == 'channel': monkeypatch.setattr(release_channel_settings, 'read_saved', lambda home: 'preview')
        elif change == 'receipt': (t.root / online.payload.QUALIFICATION).write_bytes(b'changed proof')
        elif change == 'task': t.task['xml'] = 'different task XML'
        else: t.owner.handoff_in_flight = lambda: True
    monkeypatch.setattr(desktop, 'install', changed)
    with pytest.raises(ValueError): await online.run(t.value)
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == t.original
    assert json.loads(t.path.read_bytes())['nativePhase'] == 'copy'
    assert (t.root / online.uninstall.STARTED).exists()
    assert t.children == ['e' * 32]


@pytest.mark.parametrize('change', ['root', 'phase', 'operation', 'selection', 'extra-field', 'completion'])
async def test_native_only_saved_request_change_refuses_before_removal(native_update, monkeypatch, change):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    def interrupted(*args): raise OSError('interrupted before removal')
    monkeypatch.setattr(desktop, 'remove_previous', interrupted)
    with pytest.raises(OSError): await online.run(t.value)
    value = json.loads(t.path.read_bytes())
    if change == 'root': value['root'] = value['destination'] = str(t.root.parent / 'other')
    elif change == 'phase': value['nativePhase'] = 'unrecognized'
    elif change == 'operation': value['operation'] = 'f' * 32
    elif change == 'selection': value['desktopSelection']['source'] = 'f' * 40
    elif change == 'extra-field': value['repair'] = True
    else: value['nativeOriginalComplete'] = value['nativeOriginalComplete'].replace('2.0.0', '3.0.0')
    t.path.write_bytes(online._json(value))
    before = {p: p.read_bytes() for p in (t.root / desktop.FOLDER).iterdir()}
    with pytest.raises(ValueError): await online._native_finish(t.path)
    assert {p: p.read_bytes() for p in before} == before
    assert (t.root / online.uninstall.COMPLETE).read_bytes() == t.original


def test_native_only_public_saved_finish_entry_and_same_selection_only(native_update, monkeypatch):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_update
    original = desktop.remove_previous
    def interrupted(*args): raise OSError('interrupted before removal')
    monkeypatch.setattr(desktop, 'remove_previous', interrupted)
    with pytest.raises(OSError): asyncio.run(online.run(t.value))
    monkeypatch.setattr(desktop, 'remove_previous', original)
    for argument in ({'pending_desktop': t.value['windowsDesktop']}, {'confirmed': {'new': 'offer'}}):
        with pytest.raises(ValueError, match='without another Setup selection'):
            online.continue_finish(t.path, **argument)
    assert online.continue_finish(t.path)['hostUnchanged'] is True
    assert t.children == ['e' * 32] and {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('native', [False, True])
async def test_native_only_child_retains_completed_request_but_ordinary_child_cleanup_unchanged(
        tmp_path, monkeypatch, private, native):
    root = tmp_path / 'install'; (root / 'temp').mkdir(parents=True)
    value = {'operation': 'e' * 32, **({'nativeOnly': True} if native else {})}
    request = root / 'temp' / ('online-' + value['operation'] + '-finish.json')
    python = root / 'host/python/python.exe'
    def run(command, **options):
        assert command == [str(python), '-I', '-B', '-m', 'amplifier_web.consumer_online_windows',
                           '--request', str(request)]
        assert options['env']['UV_NO_INDEX'] == '1' and options['env']['PIP_NO_INDEX'] == '1'
        if native:
            saved = json.loads(request.read_bytes()); saved['nativePhase'] = 'complete'
            request.write_bytes(online._json(saved))
        return SimpleNamespace(returncode=0, stdout=json.dumps({'schemaVersion': 1, 'ok': True}))
    monkeypatch.setattr(online.subprocess, 'run', run)
    assert (await online._child(root, python, value, 'finish'))['ok'] is True
    assert request.exists() is native
    if native: assert json.loads(request.read_bytes())['nativePhase'] == 'complete'


def test_native_only_selected_program_rejects_checkout_and_other_generation(tmp_path, monkeypatch):
    root = tmp_path / 'install'; bootstrap = root / 'host/python'
    current = {'bootstrap': str(bootstrap)}
    active = {'prefix': str(root / 'app/updates/selected')}
    monkeypatch.setattr(online.sys, 'prefix', str(bootstrap))
    monkeypatch.setattr(online, '__file__', str(tmp_path / 'checkout/consumer_online_windows.py'))
    with pytest.raises(ValueError, match='selected application'): online._native_program(root, current, None)
    monkeypatch.setattr(online, '__file__', str(bootstrap / 'site-packages/amplifier_web/consumer_online_windows.py'))
    with pytest.raises(ValueError, match='selected application'): online._native_program(root, current, active)
    monkeypatch.setattr(online.payload, 'runtime', lambda path: SimpleNamespace(python=bootstrap / 'python.exe'))
    assert online._native_program(root, current, None) == bootstrap / 'python.exe'
    monkeypatch.setattr(online.sys, 'prefix', active['prefix'])
    monkeypatch.setattr(online, '__file__', str(Path(active['prefix']) / 'site-packages/amplifier_web/consumer_online_windows.py'))
    monkeypatch.setattr(generations, 'executable', lambda value: Path(value['prefix']) / 'Scripts/python.exe')
    assert online._native_program(root, current, active) == Path(active['prefix']) / 'Scripts/python.exe'


@pytest.mark.parametrize('system,native,action', [('posix', True, 'install'), ('nt', False, 'install'),
                                               ('nt', True, 'discover'), ('nt', True, 'install')])
async def test_native_only_shared_setup_entry_is_windows_install_only(monkeypatch, system, native, action):
    from amplifier_web import consumer_online_setup as setup
    value = {'schemaVersion': 1, 'action': action, 'nativeOnly': native}
    calls = []
    async def windows(request):
        calls.append(request)
        return {'forwarded': True}
    monkeypatch.setattr(setup, 'os', SimpleNamespace(name=system))
    monkeypatch.setattr(online, 'run', windows)
    if system == 'nt' and native is True and action == 'install':
        assert await setup.run(value) == {'forwarded': True} and calls == [value]
    else:
        with pytest.raises(ValueError): await setup.run(value)
        assert not calls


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
    online._not_older(found, composed(), '2.0.0')
    changed = composed()
    changed['recipe']['runtime']['sha256'] = '0' * 64
    with pytest.raises(ValueError, match='sequence changed'):
        online._not_older(found, changed, '2.0.0')
    online._not_older(found, composed(sequence=9), '2.0.0')


@pytest.mark.parametrize('current_version,action', [
    (None, 'install'), ('1.0.0', 'update'), ('2.0.0', 'repair'), ('3.0.0', None), ('unknown', None),
])
def test_complete_media_plan_and_locked_recheck_share_version_order(tmp_path, monkeypatch, selected, current_version, action):
    from amplifier_web.consumer_online_setup import plan_result
    root = tmp_path / 'install'
    current = {'version': current_version, 'consumerBundle': composed()} if current_version else None
    found = {'kind': 'consumer' if current else 'fresh', 'status': 'installed' if current else 'available'}
    value = request(root, selected)  # Original complete ZIP delivery; no invented recipe.
    monkeypatch.setattr(online, '_current', lambda _: current)
    if action is None:
        with pytest.raises(ValueError): plan_result(value, found, {}, current)
        with pytest.raises(ValueError): online._not_older(found, value['delivery'], value['version'])
    else:
        assert plan_result(value, found, {}, current)['plan']['action'] == action
        online._not_older(found, value['delivery'], value['version'])
    assert not root.exists()


def test_complete_media_rechecks_current_version_after_the_offer(tmp_path, monkeypatch, selected):
    from amplifier_web.consumer_online_setup import plan_result
    root = tmp_path / 'install'
    current = {'version': '2.0.0'}
    found = {'kind': 'consumer', 'status': 'installed'}
    value = request(root, selected)
    assert plan_result(value, found, {}, current)['plan']['action'] == 'repair'
    current['version'] = '3.0.0'
    monkeypatch.setattr(online, '_current', lambda _: current)
    with pytest.raises(ValueError, match='newer'):
        online._not_older(found, value['delivery'], value['version'])
    assert not root.exists()


@pytest.mark.asyncio
async def test_complete_media_repair_keeps_stopped_service_and_original_data(tmp_path, monkeypatch, private, selected):
    from amplifier_web import windows_launcher_refresh as refresh
    root = tmp_path / 'install'
    home = root / 'app'; home.mkdir(parents=True)
    protected = home / 'history'; protected.write_bytes(b'original conversation')
    found = online._result(root, 'installed', 'Stopped', kind='consumer', home=str(home),
                          selection=None, operation=None, channel='preview')
    monkeypatch.setattr(online, 'discover', lambda _: found)
    monkeypatch.setattr(online, '_current', lambda _: {'version': '2.0.0', 'delivery': selected[1]})
    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(refresh, '_outside', lambda _: None)  # Separate native ancestry tests retain this guard.
    monkeypatch.setattr(refresh, 'TaskService', lambda data: SimpleNamespace(home=data))
    calls = []
    async def child(actual_root, python, value, phase):
        calls.append(phase)
        assert actual_root == root and value['channel'] == 'preview' and value['startup'] is False
        assert online._started(root)['selection'] == selected[1]
        return online._result(root, 'installed', 'Still stopped')
    monkeypatch.setattr(online, '_child', child)
    value = request(root, selected)
    value.pop('startup')  # Preserve the observed stopped state, not a fixture's explicit override.
    result = await online.run(value)
    assert result['status'] == 'installed' and calls == ['maintenance', 'finish']
    assert protected.read_bytes() == b'original conversation'
    assert not (root / online.uninstall.STARTED).exists()
    assert (root / 'new/bundle.json').read_bytes() == (selected[0] / 'bundle.json').read_bytes()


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


@pytest.mark.asyncio
@pytest.mark.parametrize('startup', [True, False])
async def test_existing_consumer_finish_succeeds_with_drifted_shortcut_bytes(
        tmp_path, monkeypatch, private, startup):
    from amplifier_web import windows_consumer_shell as shell, windows_files, deployment
    root = tmp_path / 'install'
    home = root / 'app'
    (home / 'config/services').mkdir(parents=True)
    programs = tmp_path / 'programs'
    programs.mkdir()
    state = {'registry': None, 'links': {}, 'icons': {}}

    monkeypatch.setattr(shell, 'programs', lambda: programs)
    monkeypatch.setattr(windows_files, 'address', lambda path: Path(path))
    monkeypatch.setattr(deployment, 'write_private',
                        lambda path, raw, **kw: (path.parent.mkdir(parents=True, exist_ok=True), path.write_text(raw)))

    @contextmanager
    def fake_dir(path, *, owned_root, create=False, allow_missing=False):
        path = Path(path)
        if create:
            path.mkdir(parents=True, exist_ok=True)
        def read_private(name, *, limit):
            raw = (path / name).read_bytes()
            assert len(raw) <= limit
            return raw
        def publish_private(name, content, *, replace=False):
            mode = 'wb' if replace else 'xb'
            with (path / name).open(mode) as stream:
                stream.write(content)
        @contextmanager
        def pin_private(name, *, limit):
            yield read_private(name, limit=limit)
        yield SimpleNamespace(read_private=read_private, publish_private=publish_private,
                              pin_private=pin_private)
    monkeypatch.setattr(windows_files, 'directory', fake_dir)

    @contextmanager
    def fake_link():
        def create(path, python, args, cwd, *, icon=None, app_id=None, exclude_from_new_install=False):
            state['links'][str(path)] = (str(python), args)
            state['icons'][str(path)] = (str(icon), 0) if icon is not None else ('', 0)
            Path(path).write_bytes(json.dumps({'python': str(python), 'args': args,
                                               'app_id': app_id,
                                               'exclude_from_new_install': exclude_from_new_install}).encode())
        def read(path, *, with_icon=False):
            return state['links'][str(path)] + (state['icons'][str(path)] if with_icon else ())
        yield SimpleNamespace(create=create, read=read)
    monkeypatch.setattr(shell, 'shell_link', fake_link)

    def fake_registry(target_root, values=None, *, remove=False):
        if values is not None:
            state['registry'] = dict(values)
        if state['registry'] is not None:
            return {name: (val, 4 if type(val) is int else 1) for name, val in state['registry'].items()}
    monkeypatch.setattr(shell, 'registry', fake_registry)
    monkeypatch.setattr(shell, 'registry_version',
                        lambda target_root, earlier, version: state.__setitem__(
                            'registry', {**earlier, 'DisplayVersion': version}))

    shell.install(root, '0.145.15')
    folder = programs / ('Amplifier - ' + shell.identity(root))
    shortcut = folder / 'Amplifier.lnk'
    drifted = shortcut.read_bytes() + b'\n# drifted-metadata'
    shortcut.write_bytes(drifted)

    monkeypatch.setattr(online.payload, 'record', lambda h: {
        'version': '0.145.16', 'revision': 'b' * 40, 'delivery': {}})
    monkeypatch.setattr(consumer, 'audit', lambda r: pytest.fail('existing qualification is retained'))
    monkeypatch.setattr(consumer, 'integrate', lambda r: pytest.fail('keep existing entries'))
    launched = []
    async def fake_launch(r, *, open_browser=True):
        launched.append((r, open_browser))
        return {'native': {'opened': True}}
    monkeypatch.setattr(consumer, 'launch', fake_launch)
    async def fake_observe(r):
        return {'ok': True}
    monkeypatch.setattr(online.payload, 'observe_installed', fake_observe)

    value = {'kind': 'consumer', 'operation': 'e' * 32, 'version': '0.145.16', 'revision': 'b' * 40,
             'channel': 'recommended', 'startup': startup, 'delivery': {}}
    result = await online._finish(root, value, fresh=False)
    assert result['installationComplete'] is True
    assert result['status'] == ('ready' if startup else 'installed')
    assert json.loads((root / online.uninstall.COMPLETE).read_text())['version'] == '0.145.16'
    assert json.loads((root / shell.FILE).read_text())['registry']['DisplayVersion'] == '0.145.16'
    assert shortcut.read_bytes() == drifted
    assert launched == ([(root, True)] if startup else [])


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


@pytest.fixture
def pending_native_finish(finished_repair, monkeypatch):
    from amplifier_web import windows_consumer_desktop as desktop, windows_read_files, windows_removal
    from amplifier_web import application_retention
    saved = finished_repair
    (saved.home / '.reset.lock').touch()
    incoming = saved.root.parent / 'native-client'; incoming.mkdir()
    for name, data in [('Amplifier.exe', b'MZ native entry'), ('Assets/working.zip', b'native animation')]:
        path = incoming / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
    value = {'schema_version': 1, 'product': 'amplifier-client-windows', 'version': '0.1.0-preview.4',
             'source': 'd' * 40, 'targets': ['windows-x86_64'], 'entrypoint': 'Amplifier.exe',
             'files': [{'path': p.relative_to(incoming).as_posix(), 'size': p.stat().st_size,
                        'sha256': hashlib.sha256(p.read_bytes()).hexdigest()}
                       for p in sorted(incoming.rglob('*')) if p.is_file()]}
    raw = json.dumps(value).encode(); (incoming / desktop.MANIFEST).write_bytes(raw)
    selected = desktop.selection(raw, value)
    saved.request.update(windowsDesktop={'directory': str(incoming), 'sha256': selected['manifestSha256']},
                         desktopSelection=selected)
    saved.path.write_text(json.dumps(saved.request))
    prior = {**online._complete(saved.request), 'version': '1.0.0', 'revision': 'c' * 40}
    prior.pop('desktop')
    (saved.root / online.uninstall.COMPLETE).write_text(json.dumps(prior))
    partial = saved.root / desktop.FOLDER; (partial / 'Assets').mkdir(parents=True)
    (partial / 'Amplifier.exe').write_bytes((incoming / 'Amplifier.exe').read_bytes())
    saved.incoming, saved.partial, saved.native_selection = incoming, partial, selected
    saved.state['observation']['xml'] = 'exact stopped task'
    def stopped(root, expected=None, *, home=None):
        assert root == saved.root and home == saved.home
        if (saved.state['observation']['state'], saved.state['observation']['instances']) != (3, 0):
            raise ValueError('The task is not stopped')
        if expected is not None and saved.state['observation']['xml'] != expected:
            raise ValueError('The stopped task changed')
        return saved.state['observation'], saved.state['spec']
    monkeypatch.setattr(online.upgrade, '_stopped', stopped)
    monkeypatch.setattr(application_retention, 'process_references', lambda paths: False)
    monkeypatch.setattr(windows_read_files, 'open_file', lambda path: Path(path).open('rb'))
    @contextmanager
    def folder(path):
        class Owned:
            def names(self): return [p.name for p in Path(path).iterdir()]
            def remove(self, names):
                assert names == ['desktop']
                shutil.rmtree(Path(path) / 'desktop')
                return {'leftCount': 0}
        yield Owned()
    monkeypatch.setattr(windows_removal, 'folder', folder)
    return saved


def test_native_pending_finish_is_offered_but_cannot_finish_through_completed_only_cli(pending_native_finish):
    saved = pending_native_finish
    found = online.discover(saved.root)
    assert found['status'] == 'repair-available' and found['operation']['phase'] == 'finish'
    assert found['channel'] == saved.request['channel']
    with pytest.raises(ValueError, match='matching completed payload'):
        online.continue_finish(saved.path)
    assert not (saved.partial / 'client-manifest.json').exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('permission', ['yes', 'repair', 'windowsDesktop'])
async def test_pending_native_finish_requires_explicit_same_installer_repair(pending_native_finish, monkeypatch, permission):
    saved = pending_native_finish
    value = {**saved.request}; value.pop(permission, None)
    monkeypatch.setattr(online, '_verified', lambda value: (None, {}, {}))
    monkeypatch.setattr(online, 'continue_finish', lambda *args, **kwargs: pytest.fail('no finish'))
    if permission == 'windowsDesktop':
        with pytest.raises(ValueError, match='same native Amplifier installer'):
            await online.run(value)
    else:
        assert (await online.run(value))['status'] == 'confirmation-required'


@pytest.mark.parametrize('change', ['foreign', 'changed-file', 'native-selection', 'current-source', 'journal', 'running', 'process'])
def test_pending_native_finish_refuses_unproven_content_and_state(pending_native_finish, monkeypatch, change):
    from amplifier_web import application_retention, windows_launcher_refresh as refresh
    saved = pending_native_finish
    incoming = dict(saved.request['windowsDesktop'])
    if change == 'foreign': (saved.partial / 'personal.txt').write_bytes(b'keep')
    elif change == 'changed-file': (saved.partial / 'Amplifier.exe').write_bytes(b'changed')
    elif change == 'native-selection': incoming['sha256'] = 'f' * 64
    elif change == 'current-source': saved.state['current']['revision'] = 'f' * 40
    elif change == 'journal': (saved.services / refresh.JOURNAL).write_text('{}')
    elif change == 'running': saved.state['observation']['state'] = 4
    elif change == 'process': monkeypatch.setattr(application_retention, 'process_references', lambda paths: True)
    before = {p: p.read_bytes() for p in saved.root.rglob('*') if p.is_file()}
    with pytest.raises((OSError, ValueError)):
        online.continue_finish(saved.path, pending_desktop=incoming)
    assert {p: p.read_bytes() for p in saved.root.rglob('*') if p.is_file()} == before
    assert 'preserve' not in saved.state['calls']


@pytest.mark.asyncio
async def test_pending_native_finish_checks_selected_app_order_before_settling(pending_native_finish, monkeypatch):
    saved = pending_native_finish
    before = {p: p.read_bytes() for p in saved.root.rglob('*') if p.is_file()}
    monkeypatch.setattr(online, '_verified', lambda value: (None, {}, {}))
    def older(*args):
        raise ValueError('This installation is newer than the selected channel.')
    monkeypatch.setattr(online, '_not_older', older)
    monkeypatch.setattr(online, 'continue_finish', lambda *args, **kwargs: pytest.fail('no finish'))
    with pytest.raises(ValueError, match='newer than the selected channel'):
        await online.run(saved.request)
    assert {p: p.read_bytes() for p in saved.root.rglob('*') if p.is_file()} == before


@pytest.mark.asyncio
@pytest.mark.parametrize('new_failure', [False, True])
async def test_one_repair_finishes_partial_native_then_installs_corrected_app_before_success(
        pending_native_finish, monkeypatch, new_failure):
    from amplifier_web import windows_launcher_refresh as refresh, windows_consumer_desktop as desktop
    saved = pending_native_finish
    original_request = saved.path.read_bytes()
    failure = saved.path.with_name(saved.path.stem + '-failure.json'); failure.write_text('{"status":"unknown"}')
    newer = saved.root.parent / 'newer-app'
    delivery = make_payload(newer, '3.0.0', 'e' * 40)
    manifest = json.loads((newer / 'bundle.json').read_bytes())
    value = {**saved.request, 'version': '3.0.0', 'revision': 'e' * 40,
             'payload': str(newer), 'delivery': delivery, 'startup': True}
    observed = online.discover
    def discover(destination):
        if (saved.root / online.uninstall.STARTED).exists(): return observed(destination)
        return online._result(saved.root, 'installed', 'Existing', kind='consumer', home=str(saved.home),
                              operation=None, channel='preview')
    monkeypatch.setattr(online, 'discover', discover)
    monkeypatch.setattr(online, '_verified', lambda value: (newer, delivery, manifest))
    monkeypatch.setattr(online, '_not_older', lambda *args: None)
    monkeypatch.setattr(refresh, '_outside', lambda owner: None)
    calls = []
    async def child(root, python, request, phase):
        calls.append((request['version'], phase))
        assert request['operation'] != saved.request['operation'] and request['startup'] is False
        if phase == 'maintenance':
            assert json.loads((root / online.uninstall.COMPLETE).read_bytes())['version'] == '2.0.0'
            assert desktop.verified(root, desktop.installed(root))['source'] == 'd' * 40
            if new_failure: return online._result(root, 'unknown', 'New selected app not confirmed')
            saved.state['current'] = {key: request[key] for key in ('version', 'revision', 'delivery')}
            shutil.rmtree(root / 'new'); (root / 'new.json').unlink()
            return online._result(root, 'installed', 'New selected program replaced, still stopped')
        assert phase == 'finish'
        return await online._finish(root, request, fresh=False)
    monkeypatch.setattr(online, '_child', child)
    result = await online.run(value)
    assert saved.path.read_bytes() == original_request and failure.read_text() == '{"status":"unknown"}'
    assert calls == ([('3.0.0', 'maintenance')] if new_failure else [('3.0.0', 'maintenance'), ('3.0.0', 'finish')])
    assert result['status'] == ('unknown' if new_failure else 'installed')
    complete = json.loads((saved.root / online.uninstall.COMPLETE).read_bytes())
    assert complete['version'] == ('2.0.0' if new_failure else '3.0.0')
    assert saved.state['observation']['state'] == 3


@pytest.fixture
def prepared_repair(tmp_path, monkeypatch, private, selected):
    from amplifier_web import windows_launcher_refresh as refresh, windows_removal as removal
    from amplifier_web import application_retention, installation_health, release_channel_settings
    root = tmp_path / 'installed'; home = root / 'app'
    services = home / 'config/services'; services.mkdir(parents=True)
    (root / 'temp').mkdir()
    shutil.copytree(selected[0], root / 'new')
    value = {**request(root, selected), 'root': str(root), 'kind': 'consumer',
             'phase': 'maintenance', 'operation': 'a' * 32}
    started = {'schema': 1, 'kind': 'online-setup', 'id': value['operation'], 'root': str(root),
               'selection': value['delivery'], 'phase': 'preparing'}
    request_path = root / 'temp' / ('online-' + value['operation'] + '-maintenance.json')
    request_path.write_text(json.dumps(value))
    (root / online.uninstall.STARTED).write_text(json.dumps(started))
    (root / 'new.json').write_text(json.dumps({'schema': 2, 'kind': online.payload.KIND,
        'version': value['version'], 'source': value['revision'], 'delivery': value['delivery']}))
    for name in (online.payload.RECEIPT, online.payload.QUALIFICATION):
        (root / name).write_text('{}')
    # A prepared repair retains the earlier installation's real completion shape.
    (root / online.uninstall.COMPLETE).write_text(json.dumps(online._complete({
        **value, 'version': '1.0.0', 'revision': 'c' * 40, 'operation': 'd' * 32})))
    (home / 'history').write_text('original conversation')
    state = {'calls': [], 'current': {'version': '1.0.0', 'revision': 'c' * 40,
              'installation': {'prefix': str(root / 'host/python'), 'digest': 'd' * 64}},
             'target': None, 'handoff': False, 'references': [], 'left': False,
             'run': {'pid': 42, 'created': 1234},
             'observation': {'state': 4, 'instances': 1, 'xml': '<owned-task />'},
             'spec': SimpleNamespace(registration_id='c' * 32)}
    state['health'] = {'ok': True, 'processVerified': True, **state['run']}
    owner = SimpleNamespace(spec=state['spec'], launcher=online.payload.prefix(root),
        handoff_in_flight=lambda: state['handoff'], run=lambda: state['run'])
    monkeypatch.setattr(online.payload, 'record', lambda home: state['current'])
    monkeypatch.setattr(online.payload, 'runtime', lambda root: state['calls'].append('verify-current'))
    monkeypatch.setattr(refresh, 'TaskService', lambda home: owner)
    monkeypatch.setattr(refresh, '_lock', lambda home: nullcontext())
    monkeypatch.setattr(refresh, '_outside', lambda owner: state['calls'].append('ancestry'))
    monkeypatch.setattr(service, '_read', lambda *args: (state['observation'], state['spec']))
    monkeypatch.setattr(generations, 'active', lambda home: state['target'])
    monkeypatch.setattr(generations, 'verify_candidate', lambda target: state['calls'].append('verify-active'))
    monkeypatch.setattr(release_channel_settings, 'read_saved', lambda home: 'recommended')
    async def health(home, *, expected):
        state['calls'].append(('health', expected))
        return state['health']
    monkeypatch.setattr(installation_health, 'status', health)
    def references(paths):
        state['calls'].append(('processes', paths))
        return state['references']
    monkeypatch.setattr(application_retention, 'process_references', references)
    class Folder:
        def identity(self, name):
            path = root / name
            if path.is_symlink() or path.is_junction() or not path.is_dir():
                raise PermissionError('not a real staging directory')
            st = path.stat()
            return [st.st_dev, 0, st.st_ino, 0, 0]
        def names(self): return [p.name for p in root.iterdir()]
        def remove(self, names, *, expected_folders):
            assert names == ['new']
            if (root / 'new').exists():
                assert self.identity('new') == expected_folders['new']
                state['calls'].append('remove-stage')
                if state['left']:
                    (root / 'new/bundle.json').unlink(missing_ok=True)
                    return {'leftCount': 1}
                shutil.rmtree(root / 'new')
            return {'leftCount': 0}
    monkeypatch.setattr(removal, 'folder', lambda path: nullcontext(Folder()))
    operation = {'root': str(root), 'id': value['operation']}
    return SimpleNamespace(root=root, home=home, services=services, request=value, path=request_path,
        started=started, operation=operation, state=state, owner=owner,
        previous=root / 'temp' / ('online-' + value['operation'] + '-previous.json'))


def test_prepared_discovery_offers_only_explicit_repair_without_inferring_outcome(prepared_repair):
    saved = prepared_repair
    before = {p: p.read_bytes() for p in saved.root.rglob('*') if p.is_file()}
    result = online.discover(saved.root)
    assert result['status'] == 'repair-available' and result['operation'] == saved.operation
    assert result['channel'] == 'recommended' and saved.state['calls'] == []
    assert {p: p.read_bytes() for p in before} == before and not saved.previous.exists()


@pytest.mark.parametrize('record', ['request', 'evidence'])
def test_unrecognized_preparation_records_remain_unknown(prepared_repair, record):
    saved = prepared_repair
    target = saved.path if record == 'request' else saved.previous
    target.write_text('[]')
    assert online.discover(saved.root)['status'] == 'unknown'
    assert saved.state['calls'] == [] and target.read_text() == '[]'


@pytest.mark.asyncio
@pytest.mark.parametrize('yes,repair', [(False, True), (True, False)])
async def test_old_preparation_requires_explicit_confirmation_and_repair(prepared_repair, monkeypatch, yes, repair):
    saved = prepared_repair
    monkeypatch.setattr(online, '_verified', lambda _: pytest.fail('no effects'))
    result = await online.run({**saved.request, 'yes': yes, 'repair': repair})
    assert result['status'] == 'confirmation-required' and saved.state['calls'] == []


@pytest.mark.asyncio
@pytest.mark.parametrize('selected', ['windows-x86_64', 'windows-aarch64'], indirect=True)
async def test_repair_retires_only_matching_staging_preserving_the_original_failure(prepared_repair, monkeypatch):
    saved = prepared_repair
    monkeypatch.setattr(online.payload, 'target', lambda: saved.request['target'])
    before = saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()
    protected = {p: p.read_bytes() for p in (saved.root / online.uninstall.COMPLETE,
        saved.root / online.payload.RECEIPT, saved.root / online.payload.QUALIFICATION, saved.home / 'history')}
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
    assert not (saved.root / online.uninstall.STARTED).exists()
    assert saved.path.read_bytes() == before[0]
    evidence = json.loads(saved.previous.read_bytes())
    assert evidence['outcome'] == 'unverified' and evidence['started'] == saved.started
    assert evidence['startedSha256'] == hashlib.sha256(before[1]).hexdigest()
    assert evidence['requestSha256'] == hashlib.sha256(before[0]).hexdigest()
    assert {p: p.read_bytes() for p in protected} == protected
    calls = saved.state['calls']
    assert ('health', {'version': '1.0.0', 'revision': 'c' * 40}) in calls
    assert calls[-1] == 'remove-stage'
    assert saved.state['run'] == {'pid': 42, 'created': 1234}


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['operation', 'request', 'selection', 'finish', 'payload', 'task', 'launcher',
    'stopped', 'instances', 'run', 'handoff', 'uninstall', 'journal', 'open-request', 'health', 'pid',
    'birth', 'processes', 'visibility', 'current-payload', 'active-binding', 'symlink'])
async def test_current_state_repair_refuses_unconfirmed_or_changed_state(prepared_repair, monkeypatch, change):
    from amplifier_web import application_retention, windows_launcher_refresh as refresh
    saved = prepared_repair
    if change == 'operation': saved.operation['id'] = 'd' * 32
    elif change == 'request': saved.path.write_text(json.dumps({**saved.request, 'operation': 'd' * 32}))
    elif change == 'selection': (saved.root / 'new.json').write_text('{}')
    elif change == 'finish': saved.path.with_name(saved.path.name.replace('maintenance', 'finish')).write_text('{}')
    elif change == 'payload': (saved.root / 'new/bundle.json').write_text('{}')
    elif change == 'task': saved.state['spec'] = SimpleNamespace(registration_id='d' * 32)
    elif change == 'launcher': saved.owner.launcher = saved.root / 'other'
    elif change == 'stopped': saved.state['observation']['state'] = 3
    elif change == 'instances': saved.state['observation']['instances'] = 2
    elif change == 'run': saved.state['run'] = None
    elif change == 'handoff': saved.state['handoff'] = True
    elif change == 'uninstall': monkeypatch.setattr(online.uninstall, 'unfinished', lambda root: True)
    elif change == 'journal': (saved.services / refresh.JOURNAL).write_text('{}')
    elif change == 'open-request': (saved.services / refresh.REQUEST).write_text('{"status":"open"}')
    elif change == 'health': saved.state['health']['ok'] = False
    elif change == 'pid': saved.state['health']['pid'] = 44
    elif change == 'birth': saved.state['health']['created'] = 5678
    elif change == 'processes': saved.state['references'] = [str(saved.root / 'new')]
    elif change in {'visibility', 'current-payload'}:
        def refused(*args): raise ValueError('unconfirmed')
        monkeypatch.setattr(application_retention if change == 'visibility' else online.payload,
                            'process_references' if change == 'visibility' else 'runtime', refused)
    elif change == 'active-binding': saved.state['target'] = {'bootstrap': {}}
    elif change == 'symlink':
        shutil.rmtree(saved.root / 'new')
        if os.name == 'nt':
            import _winapi
            _winapi.CreateJunction(str(saved.path.parent), str(saved.root / 'new'))
        else:
            (saved.root / 'new').symlink_to(saved.path.parent, target_is_directory=True)
    before = saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()
    with pytest.raises((OSError, ValueError, refresh.Refused)):
        await online._retire_preparation(saved.root, saved.operation)
    assert saved.path.read_bytes() == before[0]
    assert (saved.root / online.uninstall.STARTED).read_bytes() == before[1]
    assert not saved.previous.exists() and 'remove-stage' not in saved.state['calls']


@pytest.mark.asyncio
async def test_repair_rechecks_task_after_process_observation(prepared_repair, monkeypatch):
    from amplifier_web import application_retention
    saved = prepared_repair
    def raced(paths):
        saved.state['run'] = {'pid': 43, 'created': 1235}
        return []
    monkeypatch.setattr(application_retention, 'process_references', raced)
    with pytest.raises(ValueError, match='changed'):
        await online._retire_preparation(saved.root, saved.operation)
    assert not saved.previous.exists() and 'remove-stage' not in saved.state['calls']


@pytest.mark.asyncio
async def test_partial_cleanup_can_only_continue_the_same_stage_with_new_current_proof(prepared_repair):
    saved = prepared_repair; saved.state['left'] = True
    with pytest.raises(ValueError, match='still in use'):
        await online._retire_preparation(saved.root, saved.operation)
    evidence = saved.previous.read_bytes()
    assert online.discover(saved.root)['status'] == 'repair-available'
    assert (saved.root / online.uninstall.STARTED).exists() and not (saved.root / 'new/bundle.json').exists()
    saved.state['left'] = False
    await online._retire_preparation(saved.root, saved.operation)
    assert saved.previous.read_bytes() == evidence and saved.path.exists()
    assert not (saved.root / 'new').exists() and not (saved.root / online.uninstall.STARTED).exists()
    assert len([call for call in saved.state['calls'] if isinstance(call, tuple) and call[0] == 'health']) == 2


@pytest.mark.asyncio
async def test_selection_already_removed_can_finish_cleanup_without_reconstructing_stage(prepared_repair, monkeypatch):
    saved = prepared_repair
    directory = windows_files.directory
    @contextmanager
    def interrupted(path, **kwargs):
        with directory(path, **kwargs) as owned:
            original = owned.removal_private
            @contextmanager
            def guarded(name, checksum):
                with original(name, checksum) as remove:
                    def finish():
                        if name == online.uninstall.STARTED:
                            raise OSError('interrupted after selection removal')
                        remove()
                    yield finish
            owned.removal_private = guarded
            yield owned
    monkeypatch.setattr(windows_files, 'directory', interrupted)
    with pytest.raises(OSError, match='interrupted'):
        await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
    assert (saved.root / online.uninstall.STARTED).exists() and saved.previous.exists()
    monkeypatch.setattr(windows_files, 'directory', directory)
    assert online.discover(saved.root)['status'] == 'repair-available'
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / online.uninstall.STARTED).exists() and saved.path.exists()


@pytest.mark.asyncio
async def test_repair_retires_stage_beside_completed_non_setup_journal(prepared_repair):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    journal_path = saved.services / refresh.JOURNAL
    completed = json.dumps({'schema': 1, 'done': True, 'result': 'refreshed', 'registration': saved.owner.spec.registration_id})
    journal_path.write_text(completed)
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
    assert not (saved.root / online.uninstall.STARTED).exists()
    assert journal_path.read_text() == completed


@pytest.mark.asyncio
async def test_repair_retires_matching_completed_setup_refresh_journal_and_retains_baseline(prepared_repair, monkeypatch):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    previous_launcher = str(saved.root / 'launcher-0.142.5-eef9dd07')
    journal = {
        'schema': 1, 'done': True, 'result': 'refreshed', 'setup': expected_setup,
        'registration': saved.owner.spec.registration_id,
        'previous': previous_launcher, 'setupBaseline': {'proof': 'baseline-proof'},
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(journal))
    validated, retained = [], []
    monkeypatch.setattr(online.upgrade, '_maintenance_journal', lambda root, setup, value: validated.append((root, setup, value)))
    monkeypatch.setattr(refresh, '_retain_for_cleanup', lambda home, previous, *, proof: retained.append((home, previous, proof)))

    # Partial removal keeps the completed setup journal intact for retry.
    saved.state['left'] = True
    with pytest.raises(ValueError, match='still in use'):
        await online._retire_preparation(saved.root, saved.operation)
    assert journal_path.exists() and (saved.root / 'new.json').exists() and (saved.root / online.uninstall.STARTED).exists()

    # Retry completes removal of new/, launcher-refresh-journal.json, new.json, and started.
    saved.state['left'] = False
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
    assert not journal_path.exists() and not (saved.root / online.uninstall.STARTED).exists()
    assert len(validated) == 2 and validated[-1][1] == expected_setup
    assert retained[-1] == (saved.home, Path(previous_launcher), {'proof': 'baseline-proof'})


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['unfinished', 'rolled-back', 'wrong-selection', 'wrong-registration', 'corrupt', 'raced-change'])
async def test_repair_refuses_unfinished_or_mismatched_journal(prepared_repair, monkeypatch, case):
    from amplifier_web import application_retention, windows_launcher_refresh as refresh
    saved = prepared_repair
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    journal_path = saved.services / refresh.JOURNAL
    if case == 'unfinished':
        journal_path.write_text(json.dumps({'schema': 1, 'done': False, 'setup': expected_setup, 'registration': saved.owner.spec.registration_id}))
    elif case == 'rolled-back':
        journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'rolled-back', 'setup': expected_setup, 'registration': saved.owner.spec.registration_id}))
    elif case == 'wrong-selection':
        journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'refreshed', 'setup': {**expected_setup, 'selectionSha256': '0' * 64}, 'registration': saved.owner.spec.registration_id}))
    elif case == 'wrong-registration':
        journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'refreshed', 'setup': expected_setup, 'registration': 'f' * 32}))
    elif case == 'corrupt':
        journal_path.write_text('not-json')
    elif case == 'raced-change':
        journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'refreshed', 'registration': saved.owner.spec.registration_id}))
        def mutate_journal(paths):
            journal_path.write_text(json.dumps({'schema': 1, 'done': False}))
            return []
        monkeypatch.setattr(application_retention, 'process_references', mutate_journal)
    before_started = (saved.root / online.uninstall.STARTED).read_bytes()
    with pytest.raises(ValueError, match='changed'):
        await online._retire_preparation(saved.root, saved.operation)
    assert (saved.root / online.uninstall.STARTED).read_bytes() == before_started
    assert (saved.root / 'new').exists() and (saved.root / 'new.json').exists()
    assert 'remove-stage' not in saved.state['calls']


def test_explicit_finish_allows_completed_non_setup_journal_but_refuses_setup_journal(finished_repair):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = finished_repair
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'refreshed', 'setup': {'root': str(saved.root)}}))
    with pytest.raises(ValueError, match='saved result'):
        online.continue_finish(saved.path)
    journal_path.write_text(json.dumps({'schema': 1, 'done': True, 'result': 'refreshed'}))
    online.continue_finish(saved.path)
    assert not (saved.root / online.uninstall.STARTED).exists() and journal_path.exists()


def _valid_consumer_receipt_pair(root, old, version, revision, delivery):
    import base64
    from amplifier_web.app_component_graph import digest as graph_digest, validate_graph
    from amplifier_web.consumer_updates import artifacts
    canonical_delivery = {
        **delivery,
        'url': f"{artifacts.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-{delivery['target']}.zip",
    }
    receipt = {
        'schema': 2, 'kind': online.payload.KIND, 'version': version, 'revision': revision,
        'delivery': canonical_delivery, 'launcherSha256': 'd' * 64,
        'uv': str(root / 'uv/uv.exe'), 'git': str(root / 'git/cmd/git.exe'),
    }
    graph = validate_graph([{'name': 'amplifier-unified', 'version': version}])
    proof = {
        'schema': 2,
        'receiptDigest': online.payload._digest(receipt),
        'installation': old,
        'qualification': {
            'consumerBundle': canonical_delivery,
            'version': version,
            'revision': revision,
            'probe': {
                'ok': True, 'isolated': True, 'packageInEnvironment': True,
                'frontendPresent': True, 'loginAvailable': True, 'workerImportsAvailable': True,
                'version': version, 'stage': 'complete',
            },
            'componentGraph': graph,
            'componentDigest': graph_digest(graph),
            'extras': [],
        },
    }
    receipt_bytes = online._json(receipt)
    proof_bytes = online._json(proof)
    return receipt, receipt_bytes, proof_bytes, {
        online.payload.RECEIPT: base64.b64encode(receipt_bytes).decode('ascii'),
        online.payload.QUALIFICATION: base64.b64encode(proof_bytes).decode('ascii'),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize('tamper', [
    None, 'escape-previous', 'escape-unused', 'tamper-wheel', 'tamper-entries-dict',
    'tamper-entries-list', 'tamper-was-running', 'bad-consumer-b64', 'null-consumer-receipt',
    'empty-json-consumer-receipt', 'mismatched-qual-digest', 'bad-adopted-paths',
    'incomplete-qualification', 'failed-probe', 'bad-component-digest', 'symlink-previous',
])
async def test_repair_real_maintenance_journal_validation_and_unsafe_path_rejection(prepared_repair, monkeypatch, tamper):
    import base64
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': digest}
    previous_path = str(saved.root.parent / 'outside-dir') if tamper == 'escape-previous' else str(saved.root / 'launcher-0.142.5-eef9dd07')
    unused_path = str(saved.root.parent / 'outside-unused') if tamper == 'escape-unused' else str(saved.root / 'launcher-not-used')
    if tamper == 'symlink-previous':
        outside = saved.root.parent / 'outside-target'
        outside.mkdir()
        Path(previous_path).symlink_to(outside, target_is_directory=True)
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-0.142.5-windows-x86_64.zip'}
    valid_receipt, _, valid_proof_bytes, consumer_map = _valid_consumer_receipt_pair(saved.root, old_id, '0.142.5', '1' * 40, orig_delivery)
    if tamper == 'bad-consumer-b64':
        consumer_map[online.payload.RECEIPT] = '!!!not-valid-base64!!!'
    elif tamper == 'null-consumer-receipt':
        consumer_map[online.payload.RECEIPT] = None
    elif tamper == 'empty-json-consumer-receipt':
        consumer_map[online.payload.RECEIPT] = base64.b64encode(b'{}').decode('ascii')
    elif tamper == 'mismatched-qual-digest':
        bad_proof = {**json.loads(valid_proof_bytes), 'receiptDigest': '0' * 64}
        consumer_map[online.payload.QUALIFICATION] = base64.b64encode(online._json(bad_proof)).decode('ascii')
    elif tamper == 'bad-adopted-paths':
        adopted_bad = {**valid_receipt, 'paths': {}, 'adoption': {}}
        bad_proof = {**json.loads(valid_proof_bytes), 'receiptDigest': online.payload._digest(adopted_bad)}
        consumer_map[online.payload.RECEIPT] = base64.b64encode(online._json(adopted_bad)).decode('ascii')
        consumer_map[online.payload.QUALIFICATION] = base64.b64encode(online._json(bad_proof)).decode('ascii')
    elif tamper == 'incomplete-qualification':
        bad_proof = {**json.loads(valid_proof_bytes), 'qualification': {
            'consumerBundle': valid_receipt['delivery'], 'version': '0.142.5', 'revision': '1' * 40}}
        consumer_map[online.payload.QUALIFICATION] = base64.b64encode(online._json(bad_proof)).decode('ascii')
    elif tamper == 'failed-probe':
        parsed_proof = json.loads(valid_proof_bytes)
        parsed_proof['qualification']['probe']['ok'] = False
        consumer_map[online.payload.QUALIFICATION] = base64.b64encode(online._json(parsed_proof)).decode('ascii')
    elif tamper == 'bad-component-digest':
        parsed_proof = json.loads(valid_proof_bytes)
        parsed_proof['qualification']['componentDigest'] = '0' * 64
        consumer_map[online.payload.QUALIFICATION] = base64.b64encode(online._json(parsed_proof)).decode('ascii')
    entries_val = (
        {'outside.exe': 'a' * 64} if tamper == 'tamper-entries-dict' else
        ['outside.exe'] if tamper == 'tamper-entries-list' else
        {}
    )
    journal = {
        'schema': 1, 'done': True, 'result': 'refreshed', 'packaged': True,
        'wheel': str(saved.root.parent / 'outside.txt') if tamper == 'tamper-wheel' else None,
        'entries': entries_val,
        'wasRunning': True if tamper == 'tamper-was-running' else False,
        'registration': saved.owner.spec.registration_id, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': '0.142.5', 'revision': '1' * 40},
        'to': {'version': '0.142.20', 'revision': '2' * 40},
        'previous': previous_path, 'unused': unused_path,
        'pointer': None, 'setup': expected_setup, 'setupTask': '<owned-task />',
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(journal))
    # Uses the REAL online.upgrade._maintenance_journal validator (no monkeypatch).
    if tamper is not None:
        with pytest.raises(ValueError, match='changed'):
            await online._retire_preparation(saved.root, saved.operation)
        assert journal_path.exists() and (saved.root / 'new').exists()
        assert 'remove-stage' not in saved.state['calls']
    else:
        await online._retire_preparation(saved.root, saved.operation)
        assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
        assert not journal_path.exists() and not (saved.root / online.uninstall.STARTED).exists()


@pytest.mark.asyncio
async def test_child_uses_extended_timeout_budget(tmp_path, monkeypatch, private):
    root = tmp_path / 'Amplifier'
    (root / 'temp').mkdir(parents=True)
    python = root / 'host/python/python.exe'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'')
    captured = {}

    def fake_run(command, **kwargs):
        captured['command'] = command
        captured['timeout'] = kwargs.get('timeout')
        return SimpleNamespace(returncode=0, stdout=json.dumps({'schemaVersion': 1, 'ok': True, 'status': 'installed'}), stderr='')

    monkeypatch.setattr(online.subprocess, 'run', fake_run)
    response = await online._child(root, python, {'operation': 'a' * 32, 'schemaVersion': 1}, 'maintenance')
    assert response['ok'] is True
    assert online.CHILD_TIMEOUT == 7200
    assert captured['timeout'] == online.CHILD_TIMEOUT


def test_setup_entrypoints_capture_subprocess_timeout_without_empty_stdout(tmp_path, monkeypatch, capsys):
    import subprocess
    from amplifier_web import consumer_online_setup as setup_cli

    req_file = tmp_path / 'install.json'
    req_file.write_text(json.dumps({'schemaVersion': 1, 'action': 'install'}))
    secret_cmd = [str(tmp_path / 'private-python.exe'), '-m', 'amplifier_web.consumer_online_windows', '--request', str(req_file)]

    async def timed_out_run(value):
        raise subprocess.TimeoutExpired(secret_cmd, 7200)

    monkeypatch.setattr(setup_cli, 'run', timed_out_run)
    code = setup_cli.main(['--request', str(req_file)])
    out = json.loads(capsys.readouterr().out)
    assert code == 1
    assert out['ok'] is False and out['status'] == 'failed' and out['failurePhase'] == 'install'
    assert out['errorType'] == 'TimeoutExpired'
    assert out.get('failureLocation', '').startswith('amplifier_web.consumer_online_setup:main:')
    assert 'private-python.exe' not in out['message'] and str(req_file) not in out['message']

    root = tmp_path / 'Amplifier'
    child_req = root / 'temp' / ('online-' + 'b' * 32 + '-maintenance.json')
    child_req.parent.mkdir(parents=True)
    child_req.write_text(json.dumps({'schemaVersion': 1, 'phase': 'maintenance'}))
    monkeypatch.setattr(online.paths, 'raw', lambda r, rel: child_req.read_bytes())
    monkeypatch.setattr(online, '_effect', timed_out_run)
    monkeypatch.setattr(online, '_retain_failure', lambda *a, **kw: None)
    win_code = online.main(['--request', str(child_req)])
    win_out = json.loads(capsys.readouterr().out)
    assert win_code == 1
    assert win_out['ok'] is False and win_out['status'] == 'unknown'
    assert 'private-python.exe' not in win_out['message'] and str(req_file) not in win_out['message']


@pytest.mark.asyncio
@pytest.mark.parametrize('result_kind', ['rolled-back', 'unchanged'])
async def test_repair_retires_matching_rolled_back_and_unchanged_setup_journals_without_retaining_previous(
        prepared_repair, monkeypatch, result_kind):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': digest}
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-0.142.5-windows-x86_64.zip'}
    _, _, _, consumer_map = _valid_consumer_receipt_pair(saved.root, old_id, '0.142.5', '1' * 40, orig_delivery)
    journal = {
        'schema': 1, 'done': True, 'result': result_kind, 'packaged': True,
        'wheel': None, 'entries': {}, 'wasRunning': False,
        'registration': saved.owner.spec.registration_id, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': '0.142.5', 'revision': '1' * 40},
        'to': {'version': '0.144.21', 'revision': '2' * 40},
        'previous': str(saved.root / 'launcher-0.142.5-eef9dd07'),
        'unused': str(saved.root / 'launcher-not-used'),
        'pointer': None, 'setup': expected_setup, 'setupTask': '<owned-task />',
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(journal))
    retained = []
    monkeypatch.setattr(refresh, '_retain_for_cleanup', lambda home, previous, *, proof: retained.append((home, previous, proof)))

    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
    assert not journal_path.exists() and not (saved.root / online.uninstall.STARTED).exists()
    assert retained == []


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['clean', 'tamper-baseline', 'interrupted-after-journal-delete'])
async def test_repair_retires_rolled_back_damaged_baseline_using_setup_baseline_proof(
        prepared_repair, monkeypatch, mode):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-1.0.0-windows-x86_64.zip'}
    saved.state['current']['delivery'] = orig_delivery
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    current = online.payload.record(saved.home)
    snapshot = {'schema': 1, 'damaged': True, 'digest': '9' * 64}
    digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': digest}
    _, _, _, consumer_map = _valid_consumer_receipt_pair(saved.root, old_id, '1.0.0', '1' * 40, orig_delivery)
    journal = {
        'schema': 1, 'done': True, 'result': 'rolled-back', 'packaged': True,
        'wheel': None, 'entries': {}, 'wasRunning': False,
        'registration': saved.owner.spec.registration_id, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': '1.0.0', 'revision': '1' * 40},
        'to': {'version': '2.0.0', 'revision': '2' * 40},
        'previous': str(saved.root / 'launcher-1.0.0-eef9dd07'),
        'unused': str(saved.root / 'launcher-not-used'),
        'pointer': None, 'setup': expected_setup, 'setupTask': '<owned-task />',
        'setupBaseline': {'manifestSha256': current['delivery']['manifestSha256'], 'snapshot': snapshot},
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(journal))
    # Simulate damaged original host files where full payload.runtime(root) fails.
    monkeypatch.setattr(online.payload, 'runtime', lambda root: (_ for _ in ()).throw(ValueError('damaged host file')))
    monkeypatch.setattr(
        online.payload, 'repair_snapshot',
        lambda folder, *, expected_sha256: ({**snapshot, 'digest': '0' * 64} if mode == 'tamper-baseline' else snapshot),
    )

    if mode == 'tamper-baseline':
        with pytest.raises(ValueError, match='baseline changed'):
            await online._retire_preparation(saved.root, saved.operation)
        assert journal_path.exists() and (saved.root / 'new').exists()
    elif mode == 'interrupted-after-journal-delete':
        # Simulate crash immediately after journal deletion, before deleting new.json & started marker.
        from amplifier_web import windows_files as files
        orig_directory = files.directory
        tripped = {'done': False}

        def interrupting_directory(path, **kw):
            cm = orig_directory(path, **kw)
            from contextlib import contextmanager

            @contextmanager
            def wrapped_dir():
                with cm as pinned:
                    orig_removal = pinned.removal_private

                    def interrupting_removal(name, digest_hex):
                        rm_cm = orig_removal(name, digest_hex)
                        if name != 'new.json' or tripped['done']:
                            return rm_cm

                        @contextmanager
                        def wrapped_rm():
                            with rm_cm as _delete_fn:
                                def fail_once():
                                    tripped['done'] = True
                                    raise OSError('simulated power loss after journal delete')
                                yield fail_once

                        return wrapped_rm()

                    pinned.removal_private = interrupting_removal
                    yield pinned

            return wrapped_dir()

        monkeypatch.setattr(files, 'directory', interrupting_directory)
        with pytest.raises(OSError, match='simulated power loss'):
            await online._retire_preparation(saved.root, saved.operation)
        assert not journal_path.exists() and not (saved.root / 'new').exists()
        assert (saved.root / 'new.json').exists() and (saved.root / online.uninstall.STARTED).exists()
        assert saved.previous.exists() and 'setupBaseline' in json.loads(saved.previous.read_bytes())

        # Retry after interruption must succeed using setupBaseline persisted in online-<id>-previous.json.
        await online._retire_preparation(saved.root, saved.operation)
        assert not (saved.root / 'new.json').exists() and not (saved.root / online.uninstall.STARTED).exists()
    else:
        await online._retire_preparation(saved.root, saved.operation)
        assert not (saved.root / 'new').exists() and not (saved.root / 'new.json').exists()
        assert not journal_path.exists() and not (saved.root / online.uninstall.STARTED).exists()


@pytest.mark.asyncio
async def test_confirmed_run_recovers_interrupted_mid_swap_journal_via_real_undo_and_rebinds(
        prepared_repair, monkeypatch):
    from amplifier_web import windows_launcher_refresh as refresh, windows_service as service
    saved = prepared_repair
    saved.state['run'] = None
    saved.state['observation'] = {'state': 3, 'instances': 0, 'xml': '<owned-task />'}
    saved.owner.spec.data_dir = saved.home
    saved.owner.spec.python = online.payload.prefix(saved.root) / 'pythonw.exe'
    monkeypatch.setattr(service, '_read', lambda *a, **kw: (saved.state['observation'], saved.owner.spec))
    monkeypatch.setattr(online.upgrade, '_stopped', lambda root, xml=None, *, home=None: (saved.state['observation'], saved.owner.spec))
    monkeypatch.setattr(online, '_directory_witness', lambda path, *, owned_root: [1, 2, 3])
    monkeypatch.setattr(online.payload, 'read', lambda root, value=None: value if value is not None else json.loads((root / online.payload.RECEIPT).read_bytes()))

    orig_digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': orig_digest}
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-1.0.0-windows-x86_64.zip'}
    orig_receipt, orig_receipt_bytes, orig_qual_bytes, consumer_map = _valid_consumer_receipt_pair(
        saved.root, old_id, '1.0.0', 'c' * 40, orig_delivery,
    )
    prev_dir = saved.root / f"launcher-{orig_receipt['version']}-{orig_digest[:8]}"
    unused_dir = saved.root / 'launcher-not-used'

    # Simulate an interrupted maintenance swap: original host/ moved to prev_dir, replaced with new/,
    # consumer-install.json overwritten with 2.0.0 while consumer-qualified.json is still 1.0.0!
    (prev_dir / 'python').mkdir(parents=True)
    (prev_dir / 'old-marker.txt').write_text('original-1.0.0-host')
    shutil.copytree(saved.root / 'new', saved.root / 'host')
    half_receipt = {**orig_receipt, 'version': '2.0.0', 'revision': 'b' * 40}
    (saved.root / online.payload.RECEIPT).write_bytes(online._json(half_receipt))
    (saved.root / online.payload.QUALIFICATION).write_bytes(orig_qual_bytes)

    def dynamic_record(home):
        rec = json.loads((saved.root / online.payload.RECEIPT).read_bytes())
        qual = json.loads((saved.root / online.payload.QUALIFICATION).read_bytes())
        if qual.get('receiptDigest') != online.payload._digest(rec):
            raise ValueError('The installed qualification does not match consumer-install.json.')
        return {**saved.state['current'], 'version': rec['version'], 'revision': rec['revision'],
                'delivery': rec['delivery'], 'bootstrap': str(online.payload.prefix(saved.root))}

    monkeypatch.setattr(online.payload, 'record', dynamic_record)
    # Verify payload.record(saved.home) genuinely fails on this half-replaced state (Critique P1).
    with pytest.raises(ValueError, match='qualification'):
        online.payload.record(saved.home)

    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    unfinished_journal = {
        'schema': 1, 'packaged': True,
        'wheel': None, 'entries': {}, 'wasRunning': False,
        'registration': saved.owner.spec.registration_id, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': orig_receipt['version'], 'revision': orig_receipt['revision']},
        'to': {'version': '2.0.0', 'revision': 'b' * 40},
        'previous': str(prev_dir), 'unused': str(unused_dir),
        'pointer': None, 'setup': expected_setup, 'setupTask': '<owned-task />',
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(unfinished_journal))
    monkeypatch.setattr(refresh, '_unused_proof', lambda unused, journal: {'kind': 'unused-launcher', 'verified': True})
    monkeypatch.setattr(online.payload, 'qualification', lambda root, value=None: {'schema': 2})
    monkeypatch.setattr(generations, 'bootstrap_identity', lambda prefix: unfinished_journal['old'])

    # 1. Plan must succeed on the half-replaced mid-swap state via _pending_journal_current(),
    # both when payload.record() raises ValueError and when bootstrap_identity() raises FileNotFoundError
    # (e.g. an interrupted .dist-info copy missing METADATA).
    plan_req = {k: v for k, v in saved.request.items() if k not in {'root', 'kind', 'phase', 'operation', 'yes', 'repair'}}
    plan_req.update(action='plan', confirmPlan=True)
    orig_active = generations.active
    monkeypatch.setattr(generations, 'active', lambda h: (_ for _ in ()).throw(FileNotFoundError('METADATA missing')))
    planned_fnf = await online.run(plan_req)
    assert planned_fnf['status'] == 'repair-available' and planned_fnf['plan']['canConfirm'] is True
    assert planned_fnf['plan']['installedVersion'] == orig_receipt['version']
    monkeypatch.setattr(generations, 'active', orig_active)

    planned = await online.run(plan_req)
    assert planned['status'] == 'repair-available'
    assert planned['plan']['canConfirm'] is True
    assert planned['plan']['action'] == 'repair'
    assert planned['plan']['installedVersion'] == orig_receipt['version']

    # 2. Confirmed install must run REAL refresh._undo(), rebind under one lock, retire new/ & journal,
    # and advance cleanly into the new maintenance child.
    child_calls = []

    async def fake_child(root, python, request, phase):
        child_calls.append(phase)
        return {'schemaVersion': 1, 'ok': True, 'status': 'installed' if phase == 'maintenance' else 'ready',
                'installationComplete': phase == 'finish'}

    monkeypatch.setattr(online, '_child', fake_child)
    monkeypatch.setattr(
        online, '_verified',
        lambda value: (Path(value['payload']), value['delivery'], json.loads((Path(value['payload']) / 'bundle.json').read_bytes())),
    )
    install_req = {
        **plan_req, 'action': 'install', 'yes': True,
        'selection': planned['selection'], 'confirmation': planned['confirmation'],
    }
    installed = await online.run(install_req)
    assert installed['status'] == 'ready'
    assert child_calls == ['maintenance', 'finish']
    assert not journal_path.exists()
    assert not (saved.root / online.uninstall.STARTED).exists()
    assert (saved.root / online.payload.RECEIPT).read_bytes() == orig_receipt_bytes
    assert (saved.root / online.payload.QUALIFICATION).read_bytes() == orig_qual_bytes
    assert not prev_dir.exists() and (saved.root / 'host' / 'old-marker.txt').read_text() == 'original-1.0.0-host'


def test_rebind_after_rollback_rejects_unexpected_non_rollback_changes(prepared_repair, monkeypatch):
    saved = prepared_repair
    monkeypatch.setattr(online, '_directory_witness', lambda path, *, owned_root: [1, 2, 3])
    before_found, before_authority = online._bound_discovery(saved.root)
    confirmed = {**saved.request, 'destination': str(saved.root), 'selection': before_found['selection']}

    # Changing a non-rollback authority field (service state) must fail closed.
    bad_authority = {**before_authority, 'service': {**before_authority['service'], 'state': 3, 'instances': 0}}
    monkeypatch.setattr(online, '_bound_discovery', lambda dest, reserved=None: (before_found, bad_authority))
    with pytest.raises(ValueError, match='unexpectedly'):
        online._rebind_after_rollback(confirmed, before_found, before_authority)

    # Changing a non-rollback file (unified-setup-complete.json) must fail closed.
    bad_files = {**before_authority['files'], online.uninstall.COMPLETE: 'f' * 64}
    monkeypatch.setattr(online, '_bound_discovery', lambda dest, reserved=None: (before_found, {**before_authority, 'files': bad_files}))
    with pytest.raises(ValueError, match='unexpectedly'):
        online._rebind_after_rollback(confirmed, before_found, before_authority)


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'running-service', 'active-process', 'handoff-in-flight', 'rollback-incomplete',
    'raced-journal', 'raced-previous-symlink',
])
async def test_repair_refuses_unfinished_journal_recovery_when_unsafe(prepared_repair, monkeypatch, case):
    from amplifier_web import application_retention, windows_launcher_refresh as refresh, windows_service as service
    saved = prepared_repair
    if case != 'running-service':
        saved.state['run'] = None
        saved.state['service'] = {'state': 3, 'instances': 0, 'xml': '<owned-task />'}
    monkeypatch.setattr(service, '_read', lambda *a, **kw: (saved.state['service'], saved.owner.spec))
    monkeypatch.setattr(online.upgrade, '_stopped', lambda root, xml=None, *, home=None: (saved.state['service'], saved.owner.spec))
    if case == 'handoff-in-flight':
        monkeypatch.setattr(saved.owner, 'handoff_in_flight', lambda: True)

    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    expected_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': selection_hash,
    }
    digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': digest}
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-0.142.20-windows-x86_64.zip'}
    _, _, _, consumer_map = _valid_consumer_receipt_pair(saved.root, old_id, '0.142.20', '1' * 40, orig_delivery)
    prev_dir = saved.root / 'launcher-0.142.20-eef9dd07'
    prev_dir.mkdir(parents=True)
    unfinished_journal = {
        'schema': 1, 'packaged': True,
        'wheel': None, 'entries': {}, 'wasRunning': False,
        'registration': saved.owner.spec.registration_id, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': '0.142.20', 'revision': '1' * 40},
        'to': {'version': '0.144.21', 'revision': '2' * 40},
        'previous': str(prev_dir),
        'unused': str(saved.root / 'launcher-not-used'),
        'pointer': None, 'setup': expected_setup, 'setupTask': '<owned-task />',
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(unfinished_journal))

    undo_calls = []

    async def fake_undo(guarded, home, journal, wait, *, earlier=False):
        undo_calls.append(True)
        return {'rolledBack': False, 'state': 'rollback-incomplete', 'changed': True, 'settled': False, 'running': False, 'ready': False}

    monkeypatch.setattr(refresh, '_undo', fake_undo)
    if case == 'active-process':
        monkeypatch.setattr(application_retention, 'process_references', lambda refs: [9999])
    elif case == 'raced-journal':
        def mutate(refs):
            journal_path.write_text(json.dumps({**unfinished_journal, 'registration': 'f' * 32}))
            return []
        monkeypatch.setattr(application_retention, 'process_references', mutate)
    elif case == 'raced-previous-symlink':
        outside = saved.root.parent / 'raced-outside'
        outside.mkdir()
        def swap_to_symlink(refs):
            shutil.rmtree(prev_dir)
            prev_dir.symlink_to(outside, target_is_directory=True)
            return []
        monkeypatch.setattr(application_retention, 'process_references', swap_to_symlink)

    with pytest.raises(ValueError):
        await online._retire_preparation(saved.root, saved.operation)
    if case == 'rollback-incomplete':
        assert undo_calls == [True]
    else:
        assert undo_calls == []
    assert (saved.root / 'new').exists() and (saved.root / 'new.json').exists()
    assert (saved.root / online.uninstall.STARTED).exists() and journal_path.exists()


@pytest.mark.asyncio
async def test_windows_launcher_refresh_move_refuses_symlinks(tmp_path):
    from amplifier_web import windows_launcher_refresh as refresh
    outside = tmp_path / 'outside'
    outside.mkdir()
    src_link = tmp_path / 'src-link'
    src_link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        await refresh._move(src_link, tmp_path / 'dst')
    real_src = tmp_path / 'real-src'
    real_src.mkdir()
    dst_link = tmp_path / 'dst-link'
    dst_link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        await refresh._move(real_src, dst_link)




@pytest.mark.asyncio
async def test_retiring_preparation_preserves_closed_unrelated_launcher_receipt(prepared_repair):
    from amplifier_web import windows_launcher_refresh as refresh
    saved = prepared_repair
    path = saved.services / refresh.REQUEST
    raw = json.dumps({'status': 'closed', 'id': 'b' * 32, 'result': 'refreshed'}).encode()
    path.write_bytes(raw)
    await online._retire_preparation(saved.root, saved.operation)
    assert path.read_bytes() == raw


@pytest.mark.asyncio
async def test_new_ancestry_refusal_leaves_no_started_marker_or_staged_payload(tmp_path, monkeypatch, private, selected):
    from amplifier_web import windows_launcher_refresh as refresh
    root = tmp_path / 'installed'; root.mkdir()
    found = online._result(root, 'installed', 'Existing', kind='consumer', home=str(root / 'app'), operation=None)
    monkeypatch.setattr(online, 'discover', lambda _: found)
    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(online, '_not_older', lambda *args: None)
    monkeypatch.setattr(refresh, 'TaskService', lambda _: object())
    def refused(owner): raise refresh.Refused('ancestry could not be confirmed')
    monkeypatch.setattr(refresh, '_outside', refused)
    monkeypatch.setattr(online, '_child', lambda *args: pytest.fail('no child'))
    with pytest.raises(refresh.Refused, match='ancestry'):
        await online.run(request(root, selected))
    assert list(root.iterdir()) == []


@pytest.mark.asyncio
async def test_maintenance_child_rechecks_operation_after_waiting_for_admission(prepared_repair, monkeypatch):
    saved = prepared_repair
    async def maintain(*args, admission, **kwargs):
        (saved.root / online.uninstall.STARTED).unlink()
        admission()
        pytest.fail('no service stop')
    monkeypatch.setattr(online.upgrade, 'maintain', maintain)
    with pytest.raises(ValueError, match='operation changed'):
        await online._effect(saved.request)


@pytest.mark.asyncio
async def test_explicit_repair_makes_a_new_operation_from_current_startup_and_channel(prepared_repair, monkeypatch, selected):
    saved = prepared_repair
    discover = online.discover
    def observed(destination):
        if (saved.root / online.uninstall.STARTED).exists():
            return discover(destination)
        return online._result(saved.root, 'installed', 'Existing', kind='consumer', home=str(saved.home),
                              operation=None, channel='recommended')
    monkeypatch.setattr(online, 'discover', observed)
    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(online, '_not_older', lambda *args: None)
    calls = []
    async def child(root, python, value, phase):
        calls.append((value, phase))
        assert value['operation'] != saved.request['operation']
        assert value['startup'] is True and value['channel'] == 'recommended'
        assert json.loads(saved.previous.read_bytes())['outcome'] == 'unverified'
        return online._result(root, 'unknown', 'New operation retained')
    monkeypatch.setattr(online, '_child', child)
    value = {k: v for k, v in saved.request.items() if k not in {'operation', 'phase', 'startup'}}
    result = await online.run({**value, 'channel': 'recommended'})
    assert result['status'] == 'unknown' and len(calls) == 1 and calls[0][1] == 'maintenance'
    assert online._started(saved.root)['id'] == calls[0][0]['operation']
    assert saved.path.exists() and (saved.home / 'history').read_text() == 'original conversation'


@pytest.fixture
def stopped_preparation(prepared_repair, monkeypatch):
    from amplifier_web import windows_task_runtime as runtime, installation_health
    saved = prepared_repair
    saved.state.update(run=None, runtime_record=None, native_process=None)
    saved.state['observation'].update(state=3, instances=0)
    monkeypatch.setattr(runtime, 'read', lambda spec: saved.state['runtime_record'])
    monkeypatch.setattr(runtime, 'process', lambda pid: nullcontext(saved.state['native_process']))
    monkeypatch.setattr(installation_health, 'status', lambda *args, **kwargs: pytest.fail('Do not start or probe a stopped host'))
    return saved


@pytest.mark.asyncio
@pytest.mark.parametrize('exited_record', [False, True])
@pytest.mark.parametrize('active_selection', [False, True])
async def test_stopped_preparation_uses_native_exit_proof_and_keeps_history(stopped_preparation, exited_record, active_selection):
    saved = stopped_preparation
    if active_selection:
        saved.state['target'] = {'version': '1.1.0', 'revision': 'e' * 40,
                                'bootstrap': saved.state['current']['installation'],
                                'prefix': saved.home / 'updates/a/current/python'}
    if exited_record:
        saved.state['runtime_record'] = {'pid': 42, 'created': 1234, 'image': r'C:\Amplifier\python.exe'}
        saved.state['native_process'] = {**saved.state['runtime_record'], 'exited': lambda: True}
    before = saved.path.read_bytes(), (saved.home / 'history').read_bytes()
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists() and not (saved.root / online.uninstall.STARTED).exists()
    assert (saved.path.read_bytes(), (saved.home / 'history').read_bytes()) == before
    assert json.loads(saved.previous.read_bytes())['outcome'] == 'unverified'
    observations = [call for call in saved.state['calls'] if isinstance(call, tuple) and call[0] == 'processes']
    assert len(observations) == 1
    assert {str(saved.root / 'host'), str(saved.home / 'updates'), str(saved.home / 'runtime'),
            str(saved.home / 'bin'), str(saved.root / 'new')} <= set(observations[0][1])
    assert str(saved.home) not in observations[0][1]
    if active_selection:
        assert str(saved.state['target']['prefix']) in observations[0][1]
        assert saved.state['calls'].count('verify-active') == 1
    assert saved.state['run'] is None and saved.state['observation']['state'] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['live-native-run', 'native-visibility', 'installed-process', 'worker-process',
                                  'unknown-journal', 'completed-journal', 'handoff', 'unknown-state'])
async def test_stopped_preparation_refuses_live_or_uncertain_installation(stopped_preparation, monkeypatch, change):
    from amplifier_web import windows_task_runtime as runtime, windows_launcher_refresh as refresh
    saved = stopped_preparation
    if change in {'live-native-run', 'native-visibility'}:
        saved.state['runtime_record'] = {'pid': 42, 'created': 1234, 'image': r'C:\Amplifier\python.exe'}
        saved.state['native_process'] = {**saved.state['runtime_record'], 'exited': lambda: False}
        if change == 'native-visibility':
            def denied(pid): raise PermissionError('Native visibility unavailable')
            monkeypatch.setattr(runtime, 'process', denied)
    elif change == 'installed-process': saved.state['references'] = [str(saved.root / 'host')]
    elif change == 'worker-process': saved.state['references'] = [str(saved.home / 'runtime')]
    elif change in {'unknown-journal', 'completed-journal'}:
        (saved.services / refresh.JOURNAL).write_text('{}' if change == 'unknown-journal' else '{"phase":"complete"}')
    elif change == 'handoff': saved.state['handoff'] = True
    elif change == 'unknown-state': saved.state['observation']['state'] = 0
    before = saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()
    with pytest.raises((OSError, ValueError, RuntimeError)):
        await online._retire_preparation(saved.root, saved.operation)
    assert (saved.path.read_bytes(), (saved.root / online.uninstall.STARTED).read_bytes()) == before
    assert not saved.previous.exists() and 'remove-stage' not in saved.state['calls']


@pytest.mark.asyncio
async def test_stopped_preparation_allows_user_chat_app_but_blocks_foreground_host_via_repair_lock(stopped_preparation, monkeypatch):
    from amplifier_web import application_retention
    from amplifier_web.reset import repair_lock
    saved = stopped_preparation
    # Real process_references matching against a user app launched from <home>/chats/.../files/
    chat_app_cmd = f'python.exe "{saved.home / "chats" / "b419ccf3" / "files" / "arcade_launcher.py"}"'
    monkeypatch.setattr(application_retention, 'process_text', lambda: chat_app_cmd)
    monkeypatch.setattr(application_retention, 'process_references',
                        lambda paths: sorted(p for p in paths if os.path.normcase(p) in os.path.normcase(chat_app_cmd)))
    # While a manually launched foreground host holds repair_lock(home, shared=True), stopped recovery must refuse.
    with repair_lock(saved.home, shared=True):
        with pytest.raises(RuntimeError, match='already using this data directory'):
            await online._retire_preparation(saved.root, saved.operation)
    assert (saved.root / 'new').exists()
    # Once no host holds repair_lock, the unrelated chat app must NOT block stopped recovery.
    await online._retire_preparation(saved.root, saved.operation)
    assert not (saved.root / 'new').exists()


def test_pending_native_finish_blocks_foreground_host_via_repair_lock(pending_native_finish):
    from amplifier_web.reset import repair_lock
    saved = pending_native_finish
    incoming = dict(saved.request['windowsDesktop'])
    with repair_lock(saved.home, shared=True):
        with pytest.raises(RuntimeError, match='already using this data directory'):
            online.continue_finish(saved.path, pending_desktop=incoming)
    assert 'preserve' not in saved.state['calls']


@pytest.mark.asyncio
@pytest.mark.parametrize('race', ['task', 'start', 'selection'])
async def test_stopped_preparation_rechecks_after_its_one_process_observation(stopped_preparation, monkeypatch, race):
    from amplifier_web import application_retention
    saved = stopped_preparation
    def changed(paths):
        if race == 'task': saved.state['observation']['xml'] = '<replacement-task />'
        elif race == 'start': saved.state['observation'].update(state=4, instances=1)
        else: saved.state['current'] = {**saved.state['current'], 'revision': 'e' * 40}
        return []
    monkeypatch.setattr(application_retention, 'process_references', changed)
    with pytest.raises((ValueError, RuntimeError)):
        await online._retire_preparation(saved.root, saved.operation)
    assert not saved.previous.exists() and 'remove-stage' not in saved.state['calls']


@pytest.mark.asyncio
async def test_stopped_preparation_rechecks_after_preserving_evidence(stopped_preparation, monkeypatch):
    saved = stopped_preparation
    directory = windows_files.directory
    @contextmanager
    def changed(path, **kwargs):
        with directory(path, **kwargs) as owned:
            original = owned.publish_private
            def publish(name, value, **options):
                original(name, value, **options)
                if name.endswith('-previous.json'):
                    saved.state['observation'].update(state=4, instances=1)
            owned.publish_private = publish
            yield owned
    monkeypatch.setattr(windows_files, 'directory', changed)
    with pytest.raises(RuntimeError):
        await online._retire_preparation(saved.root, saved.operation)
    assert saved.previous.exists() and (saved.root / 'new/bundle.json').exists()
    assert (saved.root / online.uninstall.STARTED).exists() and 'remove-stage' not in saved.state['calls']


@pytest.mark.asyncio
async def test_repair_of_stopped_preparation_creates_fresh_operation_without_start(stopped_preparation, monkeypatch, selected):
    saved = stopped_preparation
    discover = online.discover
    def observed(destination):
        if (saved.root / online.uninstall.STARTED).exists():
            return discover(destination)
        return online._result(saved.root, 'installed', 'Existing', kind='consumer', home=str(saved.home),
                              operation=None, channel='recommended')
    monkeypatch.setattr(online, 'discover', observed)
    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(online, '_not_older', lambda *args: None)
    calls = []
    async def child(root, python, value, phase):
        calls.append(value)
        assert value['operation'] != saved.request['operation'] and value['startup'] is False
        assert phase == 'maintenance' and value['channel'] == 'recommended'
        return online._result(root, 'unknown', 'New operation retained')
    monkeypatch.setattr(online, '_child', child)
    value = {k: v for k, v in saved.request.items() if k not in {'operation', 'phase', 'startup'}}
    result = await online.run({**value, 'channel': 'recommended'})
    assert result['status'] == 'unknown' and len(calls) == 1
    assert online._started(saved.root)['id'] == calls[0]['operation']
    assert json.loads(saved.previous.read_bytes())['outcome'] == 'unverified'


def test_child_failure_retains_closed_facts_without_output_or_credentials(prepared_repair, monkeypatch, capsys):
    from amplifier_web.update_diagnostics import CommandFailure
    saved = prepared_repair
    facts = {'exitCode': 1, 'durationMs': 123, 'stdoutBytes': 50, 'stderrBytes': 20,
             'errorType': 'PermissionError', 'stdout': 'private-stdout', 'environment': 'private-key',
             'probe': {'ok': False, 'stage': 'worker-imports', 'errorType': 'ModuleNotFoundError',
                       'message': 'private-trace'},
             'commandAttempts': [{'exitCode': 1, 'stderr': 'private-stderr'}]}
    async def failed(request): raise CommandFailure(facts)
    monkeypatch.setattr(online, '_effect', failed)
    original = saved.path.read_bytes()
    assert online.main(['--request', str(saved.path)]) == 1
    stdout = capsys.readouterr().out
    assert json.loads(stdout)['status'] == 'unknown' and 'exitCode' not in stdout
    path = saved.path.with_name(saved.path.stem + '-failure.json')
    raw = path.read_text(); retained = json.loads(raw)
    assert 'private-' not in raw and 'private-' not in stdout
    assert retained['operation'] == saved.request['operation'] and retained['phase'] == 'maintenance'
    assert retained['requestSha256'] == hashlib.sha256(original).hexdigest()
    assert retained['status'] == 'unknown' and retained['error']['errorType'] == 'CommandFailure'
    assert retained['facts'] == {'exitCode': 1, 'durationMs': 123, 'stdoutBytes': 50, 'stderrBytes': 20,
        'errorType': 'PermissionError', 'probe': {'ok': False, 'stage': 'worker-imports', 'errorType': 'ModuleNotFoundError'},
        'commandAttempts': [{'exitCode': 1}]}
    assert saved.path.read_bytes() == original and (saved.root / online.uninstall.STARTED).exists()
    # Repeating the failing entry cannot replace the first diagnostic.
    facts['exitCode'] = 2
    assert online.main(['--request', str(saved.path)]) == 1
    assert path.read_text() == raw and json.loads(capsys.readouterr().out)['status'] == 'unknown'


def test_diagnostic_write_failure_does_not_replace_original_command_failure(prepared_repair, monkeypatch, capsys):
    from amplifier_web.update_diagnostics import CommandFailure
    saved = prepared_repair
    async def failed(request): raise CommandFailure({'exitCode': 7})
    monkeypatch.setattr(online, '_effect', failed)
    directory = windows_files.directory
    @contextmanager
    def unavailable(path, **kwargs):
        with directory(path, **kwargs) as owned:
            def refused(*args, **kwargs): raise PermissionError('private-diagnostic-error')
            owned.publish_private = refused
            yield owned
    monkeypatch.setattr(windows_files, 'directory', unavailable)
    assert online.main(['--request', str(saved.path)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['message'] == str(CommandFailure({})) and result['status'] == 'unknown'
    assert not saved.path.with_name(saved.path.stem + '-failure.json').exists()


def test_child_command_explanation_is_private_redacted_and_keeps_first_failure(prepared_repair, monkeypatch, capsys):
    from amplifier_web.update_diagnostics import CommandFailure
    saved = prepared_repair
    monkeypatch.setenv('TEST_API_KEY', 'fixture-secret-value')
    failure = CommandFailure({'exitCode': 1, 'stderrBytes': 120})
    failure.local_command_details = [{'exitCode': 1, 'stderr':
        'Cannot initialize interpreter\nfixture-secret-value\nhttps://private.example/path\nC:\\private\\file'}]
    async def failed(request): raise failure
    monkeypatch.setattr(online, '_effect', failed)
    assert online.main(['--request', str(saved.path)]) == 1
    output = capsys.readouterr().out
    facts = saved.path.with_name(saved.path.stem + '-failure.json').read_text()
    path = saved.path.with_name(saved.path.stem + '-command-details.json')
    first = path.read_text(); detail = json.loads(first)
    assert detail['operation'] == saved.request['operation'] and detail['phase'] == 'maintenance'
    assert detail['requestSha256'] == hashlib.sha256(saved.path.read_bytes()).hexdigest()
    assert 'Cannot initialize interpreter' in first
    assert all(text not in first for text in ('fixture-secret-value', 'private.example', 'C:\\\\private'))
    assert 'Cannot initialize interpreter' not in facts + output
    assert 'commandAttempts' not in output and 'LOCAL ONLY' in detail['privacy']
    failure.local_command_details = [{'stderr': 'later explanation'}]
    assert online.main(['--request', str(saved.path)]) == 1
    assert path.read_text() == first


def test_failure_diagnostic_requires_request_operation_and_phase_match(prepared_repair):
    saved = prepared_repair
    saved.path.write_text(json.dumps({**saved.request, 'operation': 'b' * 32}))
    online._retain_failure(saved.path, RuntimeError('private-error'))
    assert not saved.path.with_name(saved.path.stem + '-failure.json').exists()


@pytest.fixture
def plan_identity(private, monkeypatch):
    # Portable model of the opened identity. The native case below exercises
    # the real NTFS/ACL pins, rather than treating these stat tuples as proof.
    def identity(path, *, owned_root):
        assert Path(owned_root).is_relative_to(path)
        info = Path(path).stat()
        return [info.st_dev, info.st_ino]
    monkeypatch.setattr(online, '_directory_witness', identity)


async def test_windows_bound_fresh_plan_does_not_prepare_until_confirmed(tmp_path, monkeypatch, selected, plan_identity):
    root = tmp_path / 'install'
    value = {**request(root, selected), 'action': 'plan', 'confirmPlan': True}
    monkeypatch.setattr(online, '_verified', lambda value: selected)
    calls = []
    async def child(root, python, request, phase):
        calls.append(phase)
        return online._result(root, 'installed', 'Installed without starting')
    monkeypatch.setattr(online, '_child', child)
    plan = await online.run(value)
    assert plan['plan']['action'] == 'install' and plan['plan']['canConfirm']
    assert plan['plan']['requiresPrivateFolder'] is False
    assert plan['selection']['identity'] and not root.exists()
    result = await online.run({**value, 'action': 'install', 'selection': plan['selection'],
                               'confirmation': plan['confirmation']})
    assert result['status'] == 'installed' and calls == ['fresh']
    assert not (root / online.uninstall.STARTED).exists()


async def test_windows_rejects_private_folder_consent_without_an_offer(tmp_path, monkeypatch, selected, plan_identity):
    root = tmp_path / 'install'
    value = {**request(root, selected), 'action': 'plan', 'confirmPlan': True}
    plan = await online.run(value)
    monkeypatch.setattr(online, '_verified', lambda value: pytest.fail('Unoffered consent reached preparation'))
    with pytest.raises(ValueError, match='private-folder choice'):
        await online.run({**value, 'action': 'install', 'selection': plan['selection'],
                          'confirmation': plan['confirmation'], 'privateFolderConsent': True})
    assert not root.exists()


@pytest.mark.parametrize('change', ['new-root', 'new-task'])
async def test_windows_fresh_confirmation_refuses_new_target_identity(tmp_path, monkeypatch, selected, plan_identity, change):
    root = tmp_path / 'install'
    value = {**request(root, selected), 'action': 'plan', 'confirmPlan': True}
    plan = await online.run(value)
    if change == 'new-root':
        root.mkdir()
    else:
        monkeypatch.setattr(service, '_read', lambda *a: ({'state': 3, 'instances': 0, 'xml': '<changed />'}, None))
    monkeypatch.setattr(online, '_verified', lambda _: pytest.fail('changed original reached payload verification'))
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await online.run({**value, 'action': 'install', 'selection': plan['selection'],
                          'confirmation': plan['confirmation']})
    assert not (root / online.uninstall.STARTED).exists()


async def test_windows_fresh_confirmation_refuses_replaced_existing_parent(
        tmp_path, monkeypatch, selected, plan_identity):
    parent = tmp_path / 'parent'; parent.mkdir()
    root = parent / 'install'
    value = {**request(root, selected), 'action': 'plan', 'confirmPlan': True}
    plan = await online.run(value)
    parent.rename(tmp_path / 'original-parent')
    parent.mkdir()
    monkeypatch.setattr(online, '_verified', lambda _: pytest.fail('replaced parent reached preparation'))
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await online.run({**value, 'action': 'install', 'selection': plan['selection'],
                          'confirmation': plan['confirmation']})
    assert not root.exists()


@pytest.mark.parametrize('change', ['pointer', 'receipt', 'channel', 'task'])
async def test_windows_original_plan_rechecks_every_owner_inside_setup_lock(
        tmp_path, monkeypatch, selected, plan_identity, change):
    from amplifier_web.deployment import write_private
    root = tmp_path / 'install'; home = root / 'app'; home.mkdir(parents=True)
    (home / 'updates').mkdir()
    pointer = home / 'updates/application-active.json'
    receipt = root / online.payload.RECEIPT
    receipt.write_text('original receipt')
    chosen = {'value': 'preview'}
    observed = {'state': 3, 'instances': 0, 'xml': '<original />'}
    monkeypatch.setattr(service, '_read', lambda *a: (observed, SimpleNamespace(data_dir=str(home))))
    def discovery(_):
        return online._result(root, 'installed', 'Existing', kind='consumer', home=str(home),
            selection=None, operation=None, channel=chosen['value'])
    monkeypatch.setattr(online, 'discover', discovery)
    monkeypatch.setattr(online, '_current', lambda found: {'version': '2.0.0', 'delivery': selected[1]})
    monkeypatch.setattr(online, '_verified', lambda value: selected)
    value = {**request(root, selected), 'action': 'plan', 'confirmPlan': True}
    plan = await online.run(value)
    @contextmanager
    def locked(root):
        if change == 'pointer':
            write_private(pointer, '{}', owned_root=home)
        elif change == 'receipt':
            receipt.write_text('changed receipt')
        elif change == 'channel':
            chosen['value'] = 'experimental'
        else:
            observed['xml'] = '<changed />'
        yield
    monkeypatch.setattr(consumer, '_one_at_a_time', locked)
    from amplifier_web import windows_consumer_desktop as desktop
    monkeypatch.setattr(desktop, 'prepare', lambda *a: pytest.fail('no desktop effect after changed original'))
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await online.run({**value, 'action': 'install', 'selection': plan['selection'],
                          'confirmation': plan['confirmation']})
    assert not (root / online.uninstall.STARTED).exists()
    assert not (root / 'new').exists()


async def test_bound_repair_rechecks_original_after_process_read_before_retiring_stage(
        prepared_repair, plan_identity, monkeypatch):
    from amplifier_web import application_retention
    root = prepared_repair.root
    value = {**prepared_repair.request, 'action': 'plan', 'confirmPlan': True}
    plan = await online.run(value)
    assert plan['plan']['action'] == 'repair'
    confirmed = {**value, 'action': 'install', 'selection': plan['selection'], 'confirmation': plan['confirmation']}
    def changed(_):
        prepared_repair.state['observation']['xml'] = '<changed />'
        return []
    monkeypatch.setattr(application_retention, 'process_references', changed)
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await online._retire_preparation(root, prepared_repair.operation, confirmed=confirmed)
    assert (root / 'new').exists() and online._started(root) == prepared_repair.started
    assert not prepared_repair.previous.exists()


def test_bound_finish_checks_original_before_any_saved_finish_effect(finished_repair, monkeypatch):
    f = finished_repair
    calls = []
    def refuse(value):
        calls.append(value)
        raise ValueError('original changed')
    monkeypatch.setattr(online, '_require_bound', refuse)
    with pytest.raises(ValueError, match='original changed'):
        online.continue_finish(f.path, confirmed={'original': 'offer'})
    assert calls == [{'original': 'offer'}]
    assert f.state['calls'] == [] and online._started(f.root) == f.started


@pytest.mark.skipif(os.name != 'nt', reason='Requires actual Windows opened NTFS/ACL directory pins')
def test_confirmation_directory_identity_is_stable_then_changes_with_replacement():
    import uuid
    root = windows_files.address(Path.home() / ('.unified-plan-' + uuid.uuid4().hex))
    moved = root.with_name(root.name + '-previous')
    try:
        with windows_files.directory(root, owned_root=root, create=True):
            pass
        original = online._directory_witness(root, owned_root=root)
        assert online._directory_witness(root, owned_root=root) == original
        root.rename(moved)
        with windows_files.directory(root, owned_root=root, create=True):
            pass
        assert online._directory_witness(root, owned_root=root) != original
    finally:
        for path in (root, moved):
            if path.exists():
                path.rmdir()


@pytest.fixture
def native_preparation(native_stage, monkeypatch):
    from amplifier_web import release_channels
    t = native_stage
    original = Path(t.value['nativeInstaller'])
    t.value['nativeInstaller'] = str(t.source.parent / 'installer.exe')
    t.downloads = []
    def fetch(artifact, destination, *, cancelled):
        assert artifact == t.value['delivery']['recipe']['native']['installer']
        assert destination == Path(t.value['nativeInstaller']) and not cancelled.is_set()
        assert not t.stage_request.exists()
        t.downloads.append(destination)
        shutil.copyfile(original, destination)
        return destination
    t.fetch = fetch
    monkeypatch.setattr(release_channels, 'fetch', fetch)
    monkeypatch.setattr(release_channels, 'resolve', lambda *args, **kw: pytest.fail('Use the captured recipe'))
    return t


async def prepare_native(t):
    return await online.prepare_native_update(t.root / 'app', t.value['delivery'],
                                              t.value['channel'], t.value['operation'])


async def test_native_prepare_downloads_only_selected_exe_and_observes_same_original(native_preparation):
    t = native_preparation
    result = await prepare_native(t)
    assert result['readyToExit'] and len(t.downloads) == len(t.extract_calls) == 1
    assert result['requestSha256'] == hashlib.sha256(t.stage_request.read_bytes()).hexdigest()
    assert (await prepare_native(t)) == result
    observed = await online.observe_native_update(t.root / 'app', t.value['operation'])
    assert observed['readyToExit'] and observed['requestSha256'] == result['requestSha256']
    assert len(t.downloads) == len(t.extract_calls) == 1 and not t.children
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert not (t.root / online.uninstall.STARTED).exists()


@pytest.mark.parametrize('change', ['host', 'channel', 'hash', 'fetch-failure', 'extract-failure', 'prior-folder'])
async def test_native_prepare_refusal_is_terminal_but_never_replays_unknown_work(native_preparation, monkeypatch, change):
    from amplifier_web import release_channels
    t = native_preparation
    if change == 'host': t.current['revision'] = 'f' * 40
    elif change == 'channel': t.value['channel'] = 'experimental'
    elif change == 'hash': t.value['delivery']['recipe']['native']['installer']['sha256'] = 'f' * 64
    elif change == 'fetch-failure':
        def refused(*args, **kw): raise OSError('download stopped with private detail')
        monkeypatch.setattr(release_channels, 'fetch', refused)
    elif change == 'extract-failure': monkeypatch.setattr(online.subprocess, 'run', lambda *args, **kw: SimpleNamespace(returncode=7))
    else: t.source.parent.mkdir()
    result = await prepare_native(t)
    assert result['status'] == ('unknown' if change == 'prior-folder' else 'failed')
    assert result['readyToExit'] is False and not t.children
    before = (len(t.downloads), len(t.extract_calls))
    if change == 'extract-failure':
        assert (await prepare_native(t))['status'] == 'failed'
        assert (await online.observe_native_update(t.root / 'app', t.value['operation']))['status'] == 'failed'
        assert (len(t.downloads), len(t.extract_calls)) == before
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert not (t.root / online.uninstall.STARTED).exists()


async def test_cancelled_native_download_keeps_ownership_until_original_thread_ends(native_preparation, monkeypatch):
    import threading
    from amplifier_web import release_channels
    t = native_preparation
    entered, cancel_seen, release, ended = (threading.Event() for _ in range(4))
    held = []
    directory = windows_files.directory
    @contextmanager
    def tracked(path, **kwargs):
        with directory(path, **kwargs) as owner:
            held.append(Path(path))
            try: yield owner
            finally: held.remove(Path(path))
    def fetch(*args, cancelled, **kw):
        assert t.source.parent in held
        entered.set()
        assert cancelled.wait(5)
        cancel_seen.set()
        assert release.wait(5)
        assert t.source.parent in held
        ended.set()
        raise InterruptedError('Original download completed its cancellation')
    monkeypatch.setattr(windows_files, 'directory', tracked)
    monkeypatch.setattr(release_channels, 'fetch', fetch)
    pending = asyncio.create_task(prepare_native(t))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        pending.cancel()
        assert await asyncio.to_thread(cancel_seen.wait, 5)
        assert not pending.done() and t.source.parent in held
    finally:
        release.set()
        with pytest.raises(online.NativePreparationCancelled): await pending
    assert ended.is_set() and not held and not t.stage_request.exists() and not t.extract_calls
    assert (await prepare_native(t))['status'] == 'unknown'
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('change', ['missing', 'extracting', 'changed-host', 'changed-source', 'partial-finish',
                                  'complete', 'complete-restarted-host', 'complete-changed-inventory'])
async def test_native_observation_never_replays_extraction_finish_or_launch(native_preparation, monkeypatch, change):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_preparation
    await prepare_native(t)
    if change == 'missing': t.stage_request.unlink()
    elif change == 'extracting':
        record = json.loads(t.stage_request.read_bytes())
        record.update(phase='extracting', exitCode=None, desktopSelection=None)
        t.stage_request.write_text(json.dumps(record))
    elif change == 'changed-host': t.run['created'] = 'another-host-run'
    elif change == 'changed-source': (t.source / 'Amplifier.exe').write_bytes(b'changed')
    elif change == 'partial-finish' or change.startswith('complete'):
        assert (await online.run(t.value))['status'] == 'installed'
        if change == 'partial-finish':
            saved = json.loads(t.path.read_bytes()); saved['nativePhase'] = 'copy'
            t.path.write_text(json.dumps(saved))
        elif change == 'complete-restarted-host':
            t.run.update(pid=714, created='later-host-run')
            async def unavailable(*args, **kwargs):
                pytest.fail('A completed native update does not depend on later service health')
            monkeypatch.setattr(online, '_native_observe', unavailable)
        elif change == 'complete-changed-inventory':
            (t.root / desktop.FOLDER / 'Amplifier.exe').write_bytes(b'changed')
    def forbidden(*args, **kwargs): pytest.fail('Observation must have no native effects')
    monkeypatch.setattr(online, '_native_extract', forbidden)
    monkeypatch.setattr(online, '_native_run', forbidden)
    monkeypatch.setattr(online, '_native_finish', forbidden)
    monkeypatch.setattr(desktop, 'launch', forbidden)
    before = {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()}
    result = await online.observe_native_update(t.root / 'app', t.value['operation'])
    assert result['status'] == ('installed' if change in {'complete', 'complete-restarted-host'} else 'unknown')
    assert result['readyToExit'] is False
    assert {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()} == before


def cheap_native_completion_reads(t, monkeypatch):
    """The polling owner may read bounded receipts, never the mutable installation."""
    from amplifier_web import application_retention, installation_health, release_channels
    from amplifier_web import windows_consumer_desktop as desktop
    reads = []
    original = online.paths.raw
    allowed = {online._native_stage_name(t.value),
               'temp/online-' + t.value['operation'] + '-finish.json', online.uninstall.STARTED,
               online.paths.RECEIPT, online.paths.IDENTITY, online.paths.BINDING}
    def raw(root, name):
        name = Path(name).as_posix()
        assert name in allowed, 'Completion polling read a non-discriminator file: ' + name
        reads.append(name)
        return original(root, name)
    def forbidden(*args, **kwargs):
        pytest.fail('Completion polling must not scan, verify, contact or change the installation')
    monkeypatch.setattr(online.paths, 'raw', raw)
    for owner, names in (
        (online, ('_native_observe', '_native_snapshot', '_native_program', 'native_stage_source',
                  '_native_extract', '_native_run', '_native_finish', '_write')),
        (desktop, ('verified', 'native_source', 'inventory', 'installed_record', 'launch', 'install', 'remove_previous')),
        (online.payload, ('record',)), (online.upgrade, ('_set',)),
        (service, ('_read', 'command')), (consumer, ('launch',)),
        (application_retention, ('process_references',)), (installation_health, ('status',)),
        (release_channels, ('fetch', 'resolve')), (Path, ('rglob', 'iterdir')),
    ):
        for name in names:
            monkeypatch.setattr(owner, name, forbidden)
    return reads


@pytest.mark.parametrize('case,expected,read_count', [
    ('no-record', None, 2), ('extracting', None, 2), ('ready', None, 3),
    ('remove', None, 3), ('copy', None, 3), ('complete-started', None, 4),
    ('complete', 'complete', 4), ('failed', 'failed', 3),
])
async def test_native_completion_discriminator_reads_only_bounded_original_receipts(
        native_preparation, monkeypatch, case, expected, read_count):
    t = native_preparation
    if case == 'failed':
        with monkeypatch.context() as change:
            change.setattr(online.subprocess, 'run', lambda *args, **kw: SimpleNamespace(returncode=7))
            assert (await prepare_native(t))['status'] == 'failed'
    elif case != 'no-record':
        await prepare_native(t)
        if case == 'extracting':
            record = json.loads(t.stage_request.read_bytes())
            record.update(phase='extracting', exitCode=None, desktopSelection=None)
            t.stage_request.write_text(json.dumps(record))
        elif case in {'remove', 'copy', 'complete-started', 'complete'}:
            assert (await online.run(t.value))['status'] == 'installed'
            saved = json.loads(t.path.read_bytes())
            if case in {'remove', 'copy'}:
                saved['nativePhase'] = case
                t.path.write_text(json.dumps(saved))
            elif case == 'complete-started':
                online._write(t.root, online.uninstall.STARTED, online._native_started(t.root, saved))
    before = {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()}
    effects = (list(t.children), len(t.downloads), len(t.extract_calls))
    with monkeypatch.context() as guard:
        reads = cheap_native_completion_reads(t, guard)
        result = online.read_native_update_completion(t.root / 'app', t.value['operation'])
        assert reads[0] == online.paths.RECEIPT  # The canonical home/root binding stays checked.
        assert len(reads) == read_count
    if expected is None:
        assert result is None
    else:
        assert result == {
            'status': expected, 'requestSha256': hashlib.sha256(t.stage_request.read_bytes()).hexdigest(),
            'receiptSha256': result['receiptSha256'], 'channel': t.value['channel'],
            'recipe': t.value['delivery']['recipe']}
        assert len(result['receiptSha256']) == 64
        assert all(character in '0123456789abcdef' for character in result['receiptSha256'])
        assert 'installationComplete' not in result and 'readyToExit' not in result
    assert {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()} == before
    assert (t.children, len(t.downloads), len(t.extract_calls)) == effects
    assert {p: p.read_bytes() for p in t.protected} == t.protected


@pytest.mark.parametrize('change', [
    'stage-request', 'stage-destination', 'stage-shape', 'stage-json', 'finish-input', 'finish-state',
    'finish-selection', 'finish-phase', 'finish-json', 'finish-missing', 'started-shape', 'failed-with-finish',
])
async def test_native_completion_discriminator_refuses_malformed_or_mismatched_originals(
        native_preparation, monkeypatch, change):
    t = native_preparation
    await prepare_native(t)
    assert (await online.run(t.value))['status'] == 'installed'
    stage, finish = json.loads(t.stage_request.read_bytes()), json.loads(t.path.read_bytes())
    if change == 'stage-request': stage['request']['operation'] = 'd' * 32
    elif change == 'stage-destination': stage['request']['destination'] = str(t.root.parent / 'other')
    elif change == 'stage-shape': stage['sourceIdentity'] = [1]
    elif change == 'finish-input': finish['channel'] = 'preview'
    elif change == 'finish-state': finish['nativeState'] = {**finish['nativeState'], 'run': {'pid': 900}}
    elif change == 'finish-selection': finish['desktopSelection'] = {**finish['desktopSelection'], 'source': 'f' * 40}
    elif change == 'finish-phase': finish['nativePhase'] = 'unknown'
    elif change == 'finish-missing': finish.pop('nativeState')
    elif change == 'started-shape':
        online._write(t.root, online.uninstall.STARTED, {'schema': 1, 'kind': 'foreign', 'root': str(t.root)})
    elif change == 'failed-with-finish': stage.update(phase='failed', exitCode=7, desktopSelection=None)
    t.stage_request.write_bytes(b'{' if change == 'stage-json' else online._json(stage))
    t.path.write_bytes(b'{' if change == 'finish-json' else online._json(finish))
    before = {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()}
    with monkeypatch.context() as guard:
        cheap_native_completion_reads(t, guard)
        with pytest.raises((ValueError, KeyError, TypeError)):
            online.read_native_update_completion(t.root / 'app', t.value['operation'])
    assert {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()} == before


async def test_native_completion_discriminator_hashes_exact_stage_and_finish_bytes(native_preparation, monkeypatch):
    t = native_preparation
    await prepare_native(t)
    assert (await online.run(t.value))['status'] == 'installed'
    def read():
        with monkeypatch.context() as guard:
            cheap_native_completion_reads(t, guard)
            return online.read_native_update_completion(t.root / 'app', t.value['operation'])
    first = read()
    assert read() == first
    t.path.write_bytes(t.path.read_bytes() + b'\n')
    finish_changed = read()
    assert finish_changed['receiptSha256'] != first['receiptSha256']
    assert finish_changed['requestSha256'] == first['requestSha256']
    t.stage_request.write_bytes(t.stage_request.read_bytes() + b' ')
    stage_changed = read()
    assert stage_changed['requestSha256'] != finish_changed['requestSha256']
    assert stage_changed['receiptSha256'] != finish_changed['receiptSha256']
    assert (stage_changed['status'], stage_changed['channel'], stage_changed['recipe']) == (
        first['status'], first['channel'], first['recipe'])


@pytest.mark.parametrize('extra_files', [0, 200])
async def test_native_completion_discriminator_work_is_independent_of_payload_and_source_size(
        native_preparation, monkeypatch, extra_files):
    from amplifier_web import windows_consumer_desktop as desktop
    t = native_preparation
    await prepare_native(t)
    assert (await online.run(t.value))['status'] == 'installed'
    for index in range(extra_files):
        (t.source / ('unrelated-' + str(index))).write_bytes(b'x' * 4096)
    (t.root / desktop.FOLDER / 'Amplifier.exe').write_bytes(b'changed installed bytes')
    with monkeypatch.context() as guard:
        reads = cheap_native_completion_reads(t, guard)
        candidate = online.read_native_update_completion(t.root / 'app', t.value['operation'])
        assert candidate['status'] == 'complete' and len(reads) == 4
    # Candidate discovery is deliberately not installed proof. The original
    # complete-inventory owner still refuses those changed installed bytes.
    assert online.verify_native_update_completion(t.root / 'app', t.value['operation'])['status'] == 'unknown'


@pytest.mark.parametrize('case,expected', [
    ('missing', 'unknown'), ('extracting', 'unknown'), ('ready', 'unknown'), ('failed', 'failed'),
    ('copy', 'unknown'), ('complete-started', 'unknown'), ('complete', 'installed'),
    ('changed-completion', 'unknown'), ('changed-inventory', 'unknown'), ('changed-finish', 'unknown'),
])
async def test_native_completion_verification_reuses_installed_proof_without_pending_health(
        native_preparation, monkeypatch, case, expected):
    from amplifier_web import windows_consumer_desktop as desktop, installation_health
    t = native_preparation
    await prepare_native(t)
    if case in {'copy', 'complete-started', 'complete', 'changed-completion', 'changed-inventory', 'changed-finish'}:
        assert (await online.run(t.value))['status'] == 'installed'
    if case == 'missing': t.stage_request.unlink()
    elif case in {'extracting', 'failed'}:
        stage = json.loads(t.stage_request.read_bytes())
        stage.update(phase=case, exitCode=7 if case == 'failed' else None, desktopSelection=None)
        t.stage_request.write_bytes(online._json(stage))
    elif case in {'copy', 'changed-finish'}:
        finish = json.loads(t.path.read_bytes())
        if case == 'copy': finish['nativePhase'] = 'copy'
        else: finish['nativeState'] = {}
        t.path.write_bytes(online._json(finish))
    elif case == 'complete-started':
        online._write(t.root, online.uninstall.STARTED, online._native_started(t.root, t.value))
    elif case == 'changed-completion': (t.root / online.uninstall.COMPLETE).write_bytes(t.original)
    elif case == 'changed-inventory': (t.root / desktop.FOLDER / 'Amplifier.exe').write_bytes(b'changed')
    def forbidden(*args, **kwargs):
        pytest.fail('Terminal verification must not inspect pending health or continue native effects')
    for owner, names in (
        (online, ('_native_observe', '_native_program', '_native_extract', '_native_run', '_native_finish')),
        (installation_health, ('status',)), (service, ('command',)),
        (desktop, ('native_source', 'launch', 'install', 'remove_previous')),
    ):
        for name in names: monkeypatch.setattr(owner, name, forbidden)
    before = {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()}
    result = online.verify_native_update_completion(t.root / 'app', t.value['operation'])
    assert result['status'] == expected and result['readyToExit'] is False
    if expected in {'installed', 'failed'}:
        assert result['requestSha256'] == hashlib.sha256(t.stage_request.read_bytes()).hexdigest()
    if expected == 'installed':
        assert result['installationComplete'] is True
        assert await online.observe_native_update(t.root / 'app', t.value['operation']) == result
    assert {p: p.read_bytes() for p in t.root.rglob('*') if p.is_file()} == before


@pytest.mark.parametrize('case', ['success', 'eof', 'wrong-commit', 'extra-key', 'bool-schema', 'duplicate-key',
                                 'oversized', 'wrong-pid', 'wrong-birth', 'wrong-image', 'exited', 'wait-failure',
                                 'stage-changed', 'broken-terminal', 'broken-ready', 'launch-failure'])
def test_native_apply_waits_for_exact_parent_and_one_committed_original(native_preparation, monkeypatch, case):
    import io
    from amplifier_web import windows_task_runtime, windows_consumer_desktop as desktop
    t = native_preparation
    ready = asyncio.run(prepare_native(t))
    operation = t.value['operation']
    events = []
    stopped = {'value': case == 'exited'}
    parent = {'pid': 801, 'created': '123456789', 'image': str(t.root / desktop.FOLDER / 'Amplifier.exe'),
              'exited': lambda: stopped['value']}
    if case == 'wrong-pid': parent['pid'] += 1
    elif case == 'wrong-birth': parent['created'] = '123456788'
    elif case == 'wrong-image': parent['image'] = str(t.root / 'another.exe')
    def wait():
        events.append('wait')
        assert 'ready' in events and 'commit' in events
        assert desktop.installed(t.root) == t.old['desktopSelection']
        if case == 'wait-failure': raise OSError('Wait did not establish exit')
        stopped['value'] = True
    parent['wait'] = wait
    @contextmanager
    def process(pid):
        assert pid == 801
        events.append('hold')
        try: yield parent
        finally: events.append('release')
    monkeypatch.setattr(windows_task_runtime, 'process', process)
    commit = {'schemaVersion': 1, 'action': 'commit', 'operation': operation, 'requestSha256': ready['requestSha256']}
    if case == 'wrong-commit': commit['operation'] = 'f' * 32
    elif case == 'extra-key': commit['path'] = '/untrusted'
    elif case == 'bool-schema': commit['schemaVersion'] = True
    line = online._json(commit) + b'\n'
    if case == 'eof': line = b''
    elif case == 'oversized': line = b' ' * 1025 + line
    elif case == 'duplicate-key': line = line.replace(b'{', b'{"operation":"discarded",', 1)
    class Input(io.BytesIO):
        def readline(self, size):
            assert size == 1025 and events[-1] == 'ready'
            events.append('commit')
            if case == 'stage-changed': t.stage_request.write_bytes(t.stage_request.read_bytes() + b' ')
            return super().readline(size)
    class Output(io.BytesIO):
        def write(self, raw):
            value = json.loads(raw)
            assert len(raw) <= 1024
            if value['status'] == 'ready':
                assert value == {'schemaVersion': 1, 'status': 'ready', 'operation': operation,
                                 'requestSha256': ready['requestSha256']}
                if case == 'broken-ready': raise BrokenPipeError()
                events.append('ready')
            elif case == 'broken-terminal': raise BrokenPipeError()
            return super().write(raw)
    def launch(root):
        assert root == t.root and stopped['value'] and events[-1] == 'wait'
        assert desktop.installed(root) == t.incoming['desktopSelection']
        assert {p: p.read_bytes() for p in t.protected} == t.protected
        events.append('launch')
        if case == 'launch-failure': raise OSError('New app did not launch')
        return True
    monkeypatch.setattr(desktop, 'launch', launch)
    output = Output()
    result = online.apply_native_update_after_exit(t.root / 'app', operation, 801, '123456789', Input(line), output)
    installed = case in {'success', 'broken-terminal', 'launch-failure'}
    assert result['status'] == ('installed' if case in {'success', 'broken-terminal'} else
                                'cancelled' if case == 'eof' else
                                'unknown' if case in {'wait-failure', 'stage-changed', 'launch-failure'} else 'rejected')
    assert len(t.children) == int(installed)
    assert ('launch' in events) is installed
    assert {p: p.read_bytes() for p in t.protected} == t.protected
    assert desktop.installed(t.root) == (t.incoming['desktopSelection'] if installed else t.old['desktopSelection'])
    if installed:
        # A lost terminal callback cannot erase the completed original.
        assert asyncio.run(online.observe_native_update(t.root / 'app', operation))['status'] == 'installed'
    else:
        assert not t.path.exists() and not (t.root / online.uninstall.STARTED).exists()


def test_refused_is_in_error_types_and_main_projects_child_failure_facts(tmp_path, monkeypatch, capsys):
    from amplifier_web import update_diagnostics

    assert 'Refused' in update_diagnostics.ERROR_TYPES

    root = tmp_path / 'Amplifier'
    req = root / 'temp' / ('online-' + 'a' * 32 + '-maintenance.json')
    req.parent.mkdir(parents=True)
    req.write_text('{}')

    def boom(_root, _rel):
        raise PermissionError('Windows private files require trusted ownership and a non-null DACL')

    monkeypatch.setattr(online.paths, 'raw', boom)
    monkeypatch.setattr(online, '_retain_failure', lambda *_a, **_kw: None)
    code = online.main(['--request', str(req)])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    assert out['ok'] is False and out['status'] == 'unknown'
    assert out['errorType'] == 'PermissionError'
    assert out['failureLocation'].startswith('amplifier_web.consumer_online_windows:')


def test_run_closes_running_desktop_app_and_retries_prepare_on_windows(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from amplifier_web import windows_consumer, windows_consumer_desktop as desktop, windows_files as files

    root = tmp_path / 'Amplifier'
    root.mkdir()
    attempts = {'prepare': 0, 'closed': 0}

    def fake_prepare(_root, _request):
        attempts['prepare'] += 1
        if attempts['prepare'] == 1:
            raise ValueError('Quit Amplifier, then run Setup again. Your chats and saved settings will be kept.')
        return {'source': 'a' * 40, 'version': '0.1.0', 'target': 'windows-x86_64',
                'manifestSha256': 'b' * 64, 'entrypoint': 'Amplifier.exe'}

    def fake_close(_root):
        attempts['closed'] += 1
        return [4242]

    @contextmanager
    def fake_lock(*_a, **_kw):
        yield None

    found = {'kind': 'fresh', 'root': str(root), 'home': str(root / 'app')}
    value = {
        'schemaVersion': 1, 'action': 'install', 'destination': str(root), 'yes': True,
        'channel': 'recommended', 'operation': 'c' * 32, 'version': '0.145.4',
        'revision': 'd' * 40, 'target': 'windows-x86_64',
        'source': str(tmp_path / 'src'),
        'delivery': {'manifestSha256': 'e' * 64, 'target': 'windows-x86_64',
                     'url': 'https://example.com/runtime.zip', 'sha256': 'f' * 64, 'size': 10},
        'windowsDesktop': {'directory': str(tmp_path / 'desk'), 'sha256': '1' * 64},
    }

    monkeypatch.setattr(online.os, 'name', 'nt')
    monkeypatch.setattr(online, '_verified', lambda v: (Path(v['source']), v['delivery'], {}))
    monkeypatch.setattr(online, 'discover', lambda _d: dict(found))
    monkeypatch.setattr(online, '_not_older', lambda *_a, **_kw: None)
    monkeypatch.setattr(windows_consumer, '_one_at_a_time', fake_lock)
    monkeypatch.setattr(files, 'directory', fake_lock)
    monkeypatch.setattr(desktop, 'prepare', fake_prepare)
    monkeypatch.setattr(desktop, 'close_running', fake_close)
    monkeypatch.setattr(online, '_write', lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError('stop-after-prepare')))

    with pytest.raises(RuntimeError, match='stop-after-prepare'):
        asyncio.run(online.run(value))
    assert attempts == {'prepare': 2, 'closed': 1}


def _stale_handoff_fixtures(saved, monkeypatch, *, journal_result='rolled-back', setup_hash=None):
    """Create stale task-app-recovery.json, task-restart.json, and completed rollback journal on a stopped task."""
    from amplifier_web import (
        application_retention,
        windows_app_recovery as recovery,
        windows_launcher_refresh as refresh,
        windows_service as service,
        windows_task_runtime as runtime,
    )
    saved.state['run'] = None
    saved.state['service'] = {'state': 3, 'instances': 0, 'xml': '<owned-task />'}
    saved.owner.spec.supervised = True
    saved.owner.spec.data_dir = str(saved.home)
    saved.owner.spec.python = str(online.payload.prefix(saved.root) / 'pythonw.exe')
    monkeypatch.setattr(service, '_read', lambda *a, **kw: (dict(saved.state['service']), saved.owner.spec))
    monkeypatch.setattr(online.upgrade, '_stopped', lambda root, xml=None, *, home=None: (dict(saved.state['service']), saved.owner.spec))
    monkeypatch.setattr(runtime, 'read', lambda spec: None)
    monkeypatch.setattr(application_retention, 'process_references', lambda refs: [])

    @contextmanager
    def dead_process(pid):
        yield None

    monkeypatch.setattr(runtime, 'process', dead_process)

    reg = saved.owner.spec.registration_id
    run_rec = {
        'schema': 1, 'registration': reg, 'run': 'c' * 32,
        'pid': 4321, 'created': '134000000000000001',
        'image': r'C:\Amplifier\host\python\pythonw.exe',
        'phase': 'listening',
    }
    restart = {
        'schema': 1, 'run': run_rec,
        'target': {'revision': 'b' * 40, 'generation': 'e' * 32, 'attemptId': 'f' * 32},
    }
    owner_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': 'd' * 64}
    graph = [{'name': 'amplifier-unified', 'version': '0.142.20',
              'url': 'https://github.com/microsoft/amplifier-unified', 'revision': '1' * 40}]
    rec_value = {
        'schema': 1, 'registration': reg, 'restart': restart,
        'promoted': {'schema': 1, 'bootstrap': owner_id, 'revision': 'b' * 40,
                     'generation': 'e' * 32, 'version': '0.145.1', 'componentDigest': '2' * 64},
        'previous': None, 'bootstrap': owner_id, 'installation': owner_id,
        'identity': {'version': '0.142.20', 'revision': '1' * 40, 'instanceId': '3' * 32},
        'graph': graph, 'extras': [], 'artifact': None, 'status': 'prepared',
    }
    rec_path = saved.services / recovery.FILE
    restart_path = saved.services / runtime.RESTART
    rec_path.write_text(json.dumps(rec_value))
    restart_path.write_text(json.dumps(restart))

    monkeypatch.setattr(
        saved.owner, 'handoff_in_flight',
        lambda: bool(
            rec_path.exists()
            and json.loads(rec_path.read_text()).get('status') in {'prepared', 'restoring'}
        ),
    )

    digest = 'eef9dd07' + '0' * 56
    old_id = {'prefix': str(online.payload.prefix(saved.root)), 'digest': digest}
    orig_delivery = {**saved.request['delivery'], 'url': 'https://example.com/AmplifierHost-0.142.20-windows-x86_64.zip'}
    _, _, _, consumer_map = _valid_consumer_receipt_pair(saved.root, old_id, '0.142.20', '1' * 40, orig_delivery)
    journal_setup = {
        'root': str(saved.root), 'selection': str(saved.root / 'new.json'),
        'payload': str(saved.root / 'new'), 'selectionSha256': setup_hash or ('9' * 64),
    }
    journal = {
        'schema': 1, 'done': True, 'result': journal_result, 'packaged': True,
        'wheel': None, 'entries': {}, 'wasRunning': False,
        'registration': reg, 'root': str(saved.root),
        'prefix': str(online.payload.prefix(saved.root)),
        'old': old_id,
        'from': {'version': '0.142.20', 'revision': '1' * 40},
        'to': {'version': '0.145.1', 'revision': '2' * 40},
        'previous': str(saved.root / 'launcher-0.142.20-eef9dd07'),
        'unused': str(saved.root / 'launcher-not-used'),
        'pointer': None, 'setup': journal_setup, 'setupTask': '<owned-task />',
        'consumer': consumer_map,
    }
    journal_path = saved.services / refresh.JOURNAL
    journal_path.write_text(json.dumps(journal))
    return rec_path, restart_path, journal_path, journal


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['installed', 'repair-available'])
@pytest.mark.parametrize('journal_result', ['rolled-back', 'unchanged'])
async def test_repair_reconciles_stale_recovery_restart_and_completed_rollback_journal_on_stopped_task(
        stopped_preparation, monkeypatch, selected, mode, journal_result):
    saved = stopped_preparation
    rec_path, restart_path, journal_path, _ = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result=journal_result, setup_hash='9' * 64,
    )
    if mode == 'installed':
        # Simulate Arcade Run 1: no unified-setup-started.json, only stale service artifacts.
        (saved.root / online.uninstall.STARTED).unlink()
        (saved.root / 'new.json').unlink()
        shutil.rmtree(saved.root / 'new')

    real_discover = online.discover

    def fake_discover(destination):
        if (saved.root / online.uninstall.STARTED).exists():
            return real_discover(destination)
        return online._result(
            saved.root, 'installed', 'Existing', kind='consumer',
            home=str(saved.home), operation=None, channel='recommended',
        )

    monkeypatch.setattr(online, 'discover', fake_discover)
    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(online, '_not_older', lambda *a, **kw: None)

    child_calls = []

    async def fake_child(root, python, value, phase):
        child_calls.append(phase)
        assert not rec_path.exists()
        assert not restart_path.exists()
        assert not journal_path.exists()
        return online._result(root, 'installed', 'Upgraded cleanly')

    monkeypatch.setattr(online, '_child', fake_child)
    req = {k: v for k, v in saved.request.items() if k not in {'operation', 'phase', 'startup'}}
    req.update(yes=True, repair=True, channel='recommended')

    result = await online.run(req)
    assert result['status'] == 'installed'
    assert child_calls == ['maintenance', 'finish']
    assert not rec_path.exists()
    assert not restart_path.exists()
    assert not journal_path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', [
    'running-task', 'foreground-host-lock', 'active-process-ref',
    'unfinished-journal', 'refreshed-journal', 'foreign-journal',
])
async def test_repair_refuses_reconciling_unsafe_state_or_non_rollback_journal(
        stopped_preparation, monkeypatch, case):
    from amplifier_web import application_retention
    from amplifier_web.reset import repair_lock
    saved = stopped_preparation
    rec_path, restart_path, journal_path, journal = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash='9' * 64,
    )

    if case == 'running-task':
        saved.state['service'] = {'state': 4, 'instances': 1, 'xml': '<owned-task />'}
        saved.state['run'] = {'pid': 5555, 'created': '134000000000000001', 'run': 'a' * 32}
    elif case == 'active-process-ref':
        monkeypatch.setattr(application_retention, 'process_references', lambda refs: [7777])
    elif case == 'unfinished-journal':
        rec_path.unlink()
        restart_path.unlink()
        unfinished = {k: v for k, v in journal.items() if k not in {'done', 'result'}}
        journal_path.write_text(json.dumps(unfinished))
    elif case == 'refreshed-journal':
        rec_path.unlink()
        restart_path.unlink()
        journal_path.write_text(json.dumps({**journal, 'result': 'refreshed'}))
    elif case == 'foreign-journal':
        rec_path.unlink()
        restart_path.unlink()
        journal_path.write_text(json.dumps({**journal, 'registration': 'f' * 32}))

    before_rec = rec_path.read_bytes() if rec_path.exists() else None
    before_restart = restart_path.read_bytes() if restart_path.exists() else None
    before_journal = journal_path.read_bytes() if journal_path.exists() else None

    if case == 'foreground-host-lock':
        with repair_lock(saved.home, shared=True):
            with pytest.raises((OSError, RuntimeError, ValueError)):
                online._reconcile_stopped_repair_artifacts(saved.root, saved.home)
    elif case == 'active-process-ref':
        with pytest.raises(ValueError, match='still in use'):
            online._reconcile_stopped_repair_artifacts(saved.root, saved.home)
    else:
        assert online._reconcile_stopped_repair_artifacts(saved.root, saved.home)['changed'] is False

    assert (rec_path.read_bytes() if rec_path.exists() else None) == before_rec
    assert (restart_path.read_bytes() if restart_path.exists() else None) == before_restart
    assert (journal_path.read_bytes() if journal_path.exists() else None) == before_journal


def test_repair_preserves_matching_rolled_back_journal_for_baseline_proof(stopped_preparation, monkeypatch):
    saved = stopped_preparation
    selection_hash = hashlib.sha256((saved.root / 'new.json').read_bytes()).hexdigest()
    rec_path, restart_path, journal_path, _ = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash=selection_hash,
    )
    rec_path.unlink()
    restart_path.unlink()
    before_journal = journal_path.read_bytes()

    assert online._reconcile_stopped_repair_artifacts(saved.root, saved.home)['changed'] is False
    assert journal_path.read_bytes() == before_journal


def test_repair_preserves_nonmatching_rolled_back_journal_when_host_damaged_needs_baseline(
        stopped_preparation, monkeypatch):
    saved = stopped_preparation
    rec_path, restart_path, journal_path, journal = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash='9' * 64,
    )
    rec_path.unlink()
    restart_path.unlink()
    journal_with_baseline = {
        **journal,
        'setupBaseline': {'manifestSha256': 'a' * 64, 'snapshot': {'python/python.exe': 'b' * 64}},
    }
    journal_path.write_text(json.dumps(journal_with_baseline))
    monkeypatch.setattr(
        online.payload, 'runtime',
        lambda root: (_ for _ in ()).throw(ValueError('Damaged host requires setupBaseline proof')),
    )
    before_journal = journal_path.read_bytes()

    assert online._reconcile_stopped_repair_artifacts(saved.root, saved.home)['changed'] is False
    assert journal_path.read_bytes() == before_journal


def test_repair_refuses_journal_deletion_when_task_starts_during_process_scan(stopped_preparation, monkeypatch):
    from amplifier_web import application_retention
    saved = stopped_preparation
    rec_path, restart_path, journal_path, _ = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash='9' * 64,
    )
    rec_path.unlink()
    restart_path.unlink()
    before_journal = journal_path.read_bytes()
    calls = {'n': 0}

    def scan_then_start(refs):
        calls['n'] += 1
        if calls['n'] == 2:
            saved.state['service'] = {'state': 4, 'instances': 1, 'xml': '<owned-task />'}
        return []

    monkeypatch.setattr(application_retention, 'process_references', scan_then_start)
    with pytest.raises(ValueError, match='changed'):
        online._reconcile_stopped_repair_artifacts(saved.root, saved.home)
    assert journal_path.read_bytes() == before_journal


@pytest.mark.asyncio
async def test_older_unbound_repair_refuses_before_mutating_stale_artifacts(
        stopped_preparation, monkeypatch, selected):
    saved = stopped_preparation
    rec_path, restart_path, journal_path, _ = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash='9' * 64,
    )
    before_rec = rec_path.read_bytes()
    before_restart = restart_path.read_bytes()
    before_journal = journal_path.read_bytes()

    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(
        online, '_not_older',
        lambda *a, **kw: (_ for _ in ()).throw(ValueError('This installation is newer than the selected channel. Its files were kept.')),
    )
    monkeypatch.setattr(online, '_child', lambda *a, **kw: pytest.fail('no child after downgrade refusal'))

    req = {k: v for k, v in saved.request.items() if k not in {'operation', 'phase', 'startup'}}
    req.update(yes=True, repair=True, channel='recommended')

    with pytest.raises(ValueError, match='newer than the selected channel'):
        await online.run(req)

    assert rec_path.read_bytes() == before_rec
    assert restart_path.read_bytes() == before_restart
    assert journal_path.read_bytes() == before_journal


@pytest.mark.asyncio
async def test_confirmed_repair_rechecks_bound_witness_after_process_scan_before_deletion(
        stopped_preparation, monkeypatch, selected, plan_identity):
    from amplifier_web import application_retention
    saved = stopped_preparation
    rec_path, restart_path, journal_path, _ = _stale_handoff_fixtures(
        saved, monkeypatch, journal_result='rolled-back', setup_hash='9' * 64,
    )
    before_rec = rec_path.read_bytes()
    before_restart = restart_path.read_bytes()
    before_journal = journal_path.read_bytes()

    monkeypatch.setattr(online, '_verified', lambda _: selected)
    monkeypatch.setattr(online, '_not_older', lambda *a, **kw: None)
    plan_req = {k: v for k, v in saved.request.items() if k not in {'root', 'kind', 'phase', 'operation', 'yes', 'repair', 'startup'}}
    plan_req.update(action='plan', confirmPlan=True)
    planned = await online.run(plan_req)
    assert planned['plan']['canConfirm'] is True and planned['plan']['action'] == 'repair'

    mutated = {'done': False}

    def scan_and_mutate_complete(refs):
        if not mutated['done']:
            mutated['done'] = True
            complete_path = saved.root / online.uninstall.COMPLETE
            complete_path.write_text(json.dumps({**json.loads(complete_path.read_text()), 'tampered': True}))
        return []

    monkeypatch.setattr(application_retention, 'process_references', scan_and_mutate_complete)
    install_req = {
        **plan_req, 'action': 'install', 'yes': True,
        'selection': planned['selection'], 'confirmation': planned['confirmation'],
    }
    with pytest.raises(ValueError, match='changed'):
        await online.run(install_req)

    assert rec_path.read_bytes() == before_rec
    assert restart_path.read_bytes() == before_restart
    assert journal_path.read_bytes() == before_journal


def test_rebind_after_reconcile_enforces_exact_pointer_postimage(stopped_preparation, monkeypatch, plan_identity):
    from amplifier_web.consumer_online_setup import confirmation
    saved = stopped_preparation
    before_found, before_authority = online._bound_discovery(str(saved.root))
    confirmed = {
        'destination': str(saved.root), 'action': 'install', 'confirmPlan': True,
        'selection': before_found['selection'],
    }
    confirmed['confirmation'] = confirmation(confirmed, before_found, before_authority)

    swapped_authority = {
        **before_authority,
        'files': {**before_authority['files'], 'application': 'f' * 64},
    }
    swapped_found = {
        **before_found,
        'selection': {'schemaVersion': 1, 'identity': hashlib.sha256(online._json(swapped_authority)).hexdigest()},
    }
    monkeypatch.setattr(online, '_bound_discovery', lambda dest, reserved=None: (swapped_found, swapped_authority))

    # Cleanup-only reconciliation must reject ANY application pointer change.
    with pytest.raises(ValueError, match='changed unexpectedly'):
        online._rebind_after_reconcile(
            confirmed, before_found, before_authority, restored=False, expected_pointer_sha256=None,
        )

    # Restoration must reject a mismatched application pointer hash.
    with pytest.raises(ValueError, match='application selection changed unexpectedly'):
        online._rebind_after_reconcile(
            confirmed, before_found, before_authority, restored=True, expected_pointer_sha256='a' * 64,
        )

    # Restoration must accept ONLY the exact verified postimage hash.
    after_found, after_authority, rebound = online._rebind_after_reconcile(
        confirmed, before_found, before_authority, restored=True, expected_pointer_sha256='f' * 64,
    )
    assert after_authority['files']['application'] == 'f' * 64
    assert rebound['selection'] == after_found['selection']
