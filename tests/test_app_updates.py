from amplifier_web.state_records import load as load_saved_state
import asyncio
import hashlib
import json
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from urllib.request import url2pathname
import zipfile
import pytest
from amplifier_web import app_updates
from amplifier_web.service import AppError, AppService
from amplifier_web.updates import UpdateManager,work_paused
from test_service import Runtime


async def synthetic_release_artifact(folder, version, revision, *, delivery=None):
    """Offline release input with real stamp/checksum; installation stays synthetic."""
    artifacts = app_updates.artifacts
    version = artifacts.stable_version(version)
    path = Path(folder) / artifacts.filename(version)
    stamp = {'schema': 1, 'repository': artifacts.REPOSITORY, 'version': version, 'revision': revision}
    members = {artifacts.STAMP: json.dumps(stamp, sort_keys=True),
               'amplifier_web/__init__.py': '__version__=' + repr(version),
               'amplifier_unified-' + version + '.dist-info/METADATA': 'Name: amplifier-unified\nVersion: ' + version + '\n'}
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members.items():
            archive.writestr(zipfile.ZipInfo(name, (2020, 1, 1, 0, 0, 0)), data)
    observed = {'url': artifacts.SOURCE + '/releases/download/v' + version + '/' + path.name,
                'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
    assert delivery is None or delivery == observed, 'Same-app feature input must retain its selected artifact'
    return artifacts.verify({**observed, 'path': str(path)}, version, revision)


def synthetic_artifact_graph(rows, artifact):
    """Use real normalization of observed fixture metadata, including its stamp."""
    if artifact is None:
        return rows
    with zipfile.ZipFile(artifact['path']) as archive:
        stamp = json.loads(archive.read(app_updates.artifacts.STAMP))
    app = app_updates.components.normalized([{'name': 'amplifier-unified', 'version': stamp['version'],
        'direct': {'url': Path(artifact['path']).as_uri(), 'archive_info': {}}, 'stamp': stamp}], artifact=artifact)[0]
    return sorted([app if row['name'] == 'amplifier-unified' else dict(row) for row in rows], key=lambda row: row['name'])


def synthetic_tool_install(args, options):
    """Model uv's installed metadata so production prefix binding stays real."""
    root = options.get('env', {}).get('UV_TOOL_DIR')
    if 'install' not in args or not root:
        return
    source = str(args[-1]).split(' @ ')[-1]
    if not source.startswith('file:'):
        return
    wheel = Path(url2pathname(urlsplit(source).path))
    prefix = Path(root) / 'amplifier-unified'
    with zipfile.ZipFile(wheel) as archive:
        stamp = json.loads(archive.read(app_updates.artifacts.STAMP))
        relative = 'amplifier_unified-' + stamp['version'] + '.dist-info'
        dist = prefix / 'lib/python3.13/site-packages' / relative
        dist.mkdir(parents=True, exist_ok=True)
        (dist / 'METADATA').write_bytes(archive.read(relative + '/METADATA'))
    (dist / 'direct_url.json').write_text(json.dumps({'url': wheel.as_uri(), 'archive_info': {}}))
    python = prefix / 'bin/python'
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()


@pytest.fixture(autouse=True)
def base_installation(monkeypatch, tmp_path):
    monkeypatch.setattr('amplifier_web.deployment_service.unit_path', lambda: tmp_path / 'unit.service')
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: [])
    monkeypatch.setattr(app_updates.components, 'installed_graph', lambda: [{'name':'amplifier-core','version':'1.6.1'}])
    monkeypatch.setattr(app_updates.components, 'updates', AsyncMock(return_value=[]))
    monkeypatch.setattr(app_updates.artifacts, 'prepare', synthetic_release_artifact)
    async def graph(*args, artifact=None):
        return synthetic_artifact_graph([
            {'name':'amplifier-unified','version':'99.0.0','url':app_updates.SOURCE,'revision':'a'*40}], artifact)
    monkeypatch.setattr(app_updates.components, 'read_graph', AsyncMock(side_effect=graph))


def test_packaging_probe_rejects_broken_login_dependency(tmp_path):
    import subprocess
    import sys
    from amplifier_web.update_diagnostics import probe_record

    # Synthetic probe control flow, not installed-wheel qualification. Reach
    # login even when project source and the dependency interpreter are separate.
    package = tmp_path / 'amplifier_web'
    package.mkdir()
    (package / '__init__.py').write_text('__version__="99.0.0"\n')
    (package / 'server.py').write_text('def create_app(): pass\n')
    (package / 'static').mkdir()
    (package / 'static/index.html').write_text('')
    (tmp_path / 'pam.py').write_text('raise ModuleNotFoundError("missing PAM dependency")\n')
    runner = (
        'import sys\n'
        'sys.path.insert(0,sys.argv[1])\n'
        'sys.prefix=sys.argv[1]\n'
        'sys.argv=sys.argv[:1]\n'
        'exec(' + repr(app_updates.PROBE) + ')\n'
    )
    result = subprocess.run([sys.executable, '-I', '-S', '-c', runner, str(tmp_path)],
                            cwd=tmp_path, capture_output=True, text=True, timeout=30)
    record = probe_record(result.stdout)
    assert result.returncode == 1
    assert record is not None
    assert record['ok'] is False and record['isolated'] is True
    assert record['packageInEnvironment'] is True and record['frontendPresent'] is True
    assert record['stage'] == 'login' and record['errorType'] == 'ModuleNotFoundError'
    assert 'missing PAM dependency' not in result.stdout+result.stderr


@pytest.mark.parametrize("bootstrap_kind", ["current", "web-only", "leaking", "missing-operations"])
def test_candidate_probe_checks_worker_import_boundary(tmp_path, bootstrap_kind):
    import shutil
    import subprocess
    import sys
    from amplifier_web.update_diagnostics import probe_record

    # The simulated host sees the app-owned sibling packages. Only the clean child can
    # distinguish the original bootstrap defect from a healthy host import.
    source = Path(app_updates.__file__).parent
    package = tmp_path / "amplifier_web"
    package.mkdir()
    (package / "__init__.py").write_text('__version__="99.0.0"\n')
    (package / "server.py").write_text("def create_app(): pass\n")
    (package / "static").mkdir()
    (package / "static/index.html").write_text("")
    shutil.copy2(source / "runtime_bootstrap.py", package)
    shutil.copy2(source / "collaboration_input.py", package)
    shutil.copy2(source / "task_binding.py", package)
    shutil.copytree(source.parent / "amplifier_operations", tmp_path / "amplifier_operations")
    shutil.copytree(source.parent / "amplifier_kernels", tmp_path / "amplifier_kernels")
    (tmp_path / "pam.py").write_text("def authenticate(*args): return True\n")
    metadata = tmp_path / "amplifier_unified-99.0.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text("Metadata-Version: 2.1\nName: amplifier-unified\nVersion: 99.0.0\n")
    if bootstrap_kind == "web-only":
        path = package / "runtime_bootstrap.py"
        original = path.read_text()
        broken = original.replace(
            '("amplifier_web", "amplifier_operations", "amplifier_kernels")', '("amplifier_web",)'
        )
        assert broken != original, "The web-only fault must change the current bootstrap"
        path.write_text(broken)
    elif bootstrap_kind == "leaking":
        path = package / "runtime_bootstrap.py"
        path.write_text(path.read_text().replace(
            '    app_root = Path(__file__).resolve().parent.parent',
            '    app_root = Path(__file__).resolve().parent.parent\n    sys.path.insert(0, str(app_root))',
        ))
    elif bootstrap_kind == "missing-operations":
        shutil.rmtree(tmp_path / "amplifier_operations")
    runner = (
        "import sys\n"
        "sys.path.insert(0,sys.argv[1])\n"
        "sys.prefix=sys.argv[1]\n"
        "sys.argv=sys.argv[:1]\n"
        "exec(" + repr(app_updates.PROBE) + ")\n"
    )
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", runner, str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
    )
    record = probe_record(result.stdout)
    if bootstrap_kind == "current":
        assert result.returncode == 0, result.stderr + result.stdout
        assert record["ok"] and record["workerImportsAvailable"]
    else:
        assert result.returncode != 0
        assert record["stage"] == "worker-imports" and record["errorType"] == "AssertionError"
        assert "workerImportsAvailable" not in record
        assert "Traceback" not in result.stdout + result.stderr
        assert str(tmp_path) not in result.stdout + result.stderr


async def test_release_check_requires_exact_recipe_revision(monkeypatch):
    from amplifier_web import release_channels, consumer_updates
    from test_release_channels import recipe, artifact
    selected = recipe('99.0.0')
    calls=[]
    def resolve(name):
        calls.append(name)
        return {'channel': name, 'recipe': selected, 'artifact': artifact('recipe.json')}
    monkeypatch.setattr(release_channels, 'resolve', resolve)
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: None)
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=True))
    monkeypatch.setattr(release_channels, 'read_public', lambda _, *, limit: (_ for _ in ()).throw(OSError('notes unavailable')))
    monkeypatch.setattr(app_updates, 'process', AsyncMock(side_effect=AssertionError('No Git or account fallback')))
    result=await app_updates.check()
    assert result['status']=='update' and result['revision']==selected['revision']
    assert calls==['recommended'] and result['releaseNotesWarning']


@pytest.mark.parametrize('change', ['unchanged', 'new-runtime', 'sequence', 'native'])
async def test_same_application_version_tracks_selected_runtime_recipe(monkeypatch, change):
    from amplifier_web import release_channels, consumer_updates
    from test_release_channels import recipe, artifact
    current = recipe('1.2.3', sequence=2)
    selected = recipe('1.2.3', sequence=2 if change == 'unchanged' else 3)
    if change == 'new-runtime':
        selected['runtime'] = artifact('runtime-next.zip', b'new compatible runtime')
        selected['manifest'] = artifact('manifest-next.json', b'new composed inventory')
    if change == 'native':
        from test_release_channels import native_recipe
        current['target'] = selected['target'] = 'windows-x86_64'
        selected.update(schemaVersion=2, native=native_recipe()['native'])
    selected_artifact = artifact('recipe.json', json.dumps(selected).encode())
    selection = {'channel': 'recommended', 'recipe': selected, 'artifact': selected_artifact}
    calls = []

    def resolve(name):
        calls.append(name)
        return selection

    def no_public_read(*args, **kwargs):
        raise AssertionError('Same-version selection needs no other public read')

    monkeypatch.setattr(app_updates, '__version__', '1.2.3')
    monkeypatch.setattr(app_updates, 'application_state',
                        lambda: {'current': '1.2.3', 'status': 'not_checked', 'canInstall': True})
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: {'recipe': current})
    monkeypatch.setattr(release_channels, 'resolve', resolve)
    monkeypatch.setattr(release_channels, 'read_public', no_public_read)
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', AsyncMock(return_value=True))
    no_fallback = AsyncMock(side_effect=AssertionError('The selected recipe owns the runtime'))
    monkeypatch.setattr(app_updates, 'process', no_fallback)
    monkeypatch.setattr(app_updates, 'github_read', no_fallback)
    monkeypatch.setattr(app_updates.components, 'updates', no_fallback)

    result = await app_updates.check()
    assert calls == ['recommended']
    assert result['status'] == ('update' if change == 'new-runtime' else 'current')
    assert result['latest'] == 'v1.2.3' and result['revision'] == current['revision']
    assert result['channel'] == 'recommended' and result['releaseBehind'] is False
    assert result['consumerBundle'] == release_channels.delivery(selection)
    assert result['releaseRecipe'] == selected_artifact and result['releaseSequence'] == selected['sequence']
    assert result['componentUpdates'] == []
    if change in {'sequence', 'native'}:
        # Delivery changes alone must not even ask to prepare the host launcher.
        app_updates._composed_bootstrap_ready.assert_not_awaited()
    no_fallback.assert_not_awaited()


@pytest.mark.parametrize('change,expected', [
    ('native', 'update'), ('wrapper', 'current'), ('older-native', 'current'),
    ('older-sequence', 'current'), ('changed-sequence', 'unverified'),
    ('missing', 'unverified'), ('changed-inventory', 'unverified'),
    ('headless', None), ('unexpected-desktop', 'unverified'),
])
async def test_native_offer_observes_setup_without_turning_it_into_a_host_update(
        monkeypatch, tmp_path, change, expected):
    import copy
    from unittest.mock import Mock
    from amplifier_web import consumer_updates, release_channels
    from amplifier_web import windows_consumer_desktop as desktop, windows_consumer_paths
    from test_release_channels import native_recipe, observed_desktop, artifact

    current = native_recipe(sequence=2, version='0.2.0')
    selected = native_recipe(sequence=3, version='0.3.0')
    selected['native'].update(source='d' * 40, manifestSha256='e' * 64)
    saved = desktop.completion(observed_desktop(current), recipe=current)
    if change == 'wrapper':
        selected['native'] = {**current['native'], 'installer': artifact('new-wrapper.exe')}
    elif change == 'older-native':
        selected['native']['version'] = '0.1.0'
    elif change == 'older-sequence':
        selected['sequence'] = 1
    elif change == 'changed-sequence':
        selected['sequence'] = 2
    elif change in {'missing', 'headless', 'unexpected-desktop'}:
        saved = None
    root = tmp_path / 'installation'
    completion = None if change == 'missing' else {'schema': 1, 'packaged': True,
                                                **({'desktop': saved} if saved else {})}
    if change == 'unexpected-desktop':
        (root / desktop.FOLDER).mkdir(parents=True)
    reader = Mock(return_value=completion)
    verify = Mock(side_effect=ValueError('SECRET changed path') if change == 'changed-inventory' else None)
    monkeypatch.setattr(desktop, 'installed_completion', reader)
    monkeypatch.setattr(desktop, 'verified', verify)
    monkeypatch.setattr(windows_consumer_paths, 'from_home', lambda _: root)
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(app_updates, '__version__', '1.2.3')
    monkeypatch.setattr(consumer_updates, 'current_delivery', lambda: {'recipe': current})
    monkeypatch.setattr(release_channels, 'resolve', lambda _: {
        'channel': 'recommended', 'recipe': selected, 'artifact': artifact('recipe.json')})
    forbidden = AsyncMock(side_effect=AssertionError('No host preparation, fetch or process'))
    monkeypatch.setattr(app_updates, '_composed_bootstrap_ready', forbidden)
    monkeypatch.setattr(app_updates, 'process', forbidden)
    monkeypatch.setattr(release_channels, 'fetch', Mock(side_effect=AssertionError('No download')))
    before = copy.deepcopy((current, selected, saved))

    # A host sequence collision is its own refusal; otherwise native metadata
    # has its own outcome without losing the verified host comparison.
    if change == 'changed-sequence':
        current['sequence'] = 1
        before = copy.deepcopy((current, selected, saved))
    result = await app_updates.check()
    assert result['status'] == 'current'
    if expected is None:
        assert 'native' not in result
    else:
        assert result['native']['status'] == expected
        assert result['native']['updateAvailable'] is (expected == 'update')
    assert 'SECRET' not in json.dumps(result)
    assert (current, selected, saved) == before
    reader.assert_called_once_with(root)
    if saved is not None:
        verify.assert_called_once_with(root, observed_desktop(native_recipe(version='0.2.0')), contents=False)
    else:
        verify.assert_not_called()
        assert 'current' not in result.get('native', {})
    forbidden.assert_not_awaited()
    release_channels.fetch.assert_not_called()


async def test_native_check_projection_does_not_rescan_or_restage_the_host(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from amplifier_web.update_health import maintenance_view
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    native = {'id': 'native-application', 'name': 'Amplifier desktop app', 'current': '0.1.0',
              'latest': '0.2.0', 'status': 'update', 'updateAvailable': True}
    application = {'id': 'application', 'kind': 'app', 'status': 'current', 'native': native}
    monkeypatch.setattr(app_updates, 'check', AsyncMock(return_value=application))
    monkeypatch.setattr(manager, 'inventory_sources', AsyncMock(return_value=[]))
    forbidden = AsyncMock(side_effect=AssertionError('An app-only offer must not replace the host'))
    monkeypatch.setattr(app_updates, 'stage', forbidden)
    monkeypatch.setattr(app_updates, 'activate', forbidden)
    monkeypatch.setattr(app_updates, 'native_application', Mock(side_effect=AssertionError('No render IO')))
    try:
        await manager.check()
        state = service.state['updates']
        assert state['application']['native'] == native
        assert not state['appAvailable'] and not state['available']
        for _ in range(10):
            assert maintenance_view(service)['parts'][1] == native
        # The direct/repeated app action must not manufacture a host candidate.
        await manager.app()
        assert not state.get('pendingApp') and not work_paused(service.state)
        forbidden.assert_not_awaited()
    finally:
        await service.close()


async def test_restart_does_not_turn_same_version_runtime_offer_into_current(tmp_path):
    from amplifier_web import __version__
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    service.state['updates'] = {'application': {
        'id': 'application', 'status': 'update', 'latest': 'v' + __version__,
        'releaseRecipe': {'url': 'https://example.invalid/recipe.json'},
        'native': {'status': 'update', 'updateAvailable': True}}, 'appAvailable': True}
    manager = UpdateManager(service)
    service.update_manager = manager
    try:
        state = service.state['updates']
        assert state['application']['status'] == 'not_checked'
        assert state['application']['native']['status'] == 'not_checked'
        assert not state['application']['native']['updateAvailable'] and not state['appAvailable']
    finally:
        await service.close()


@pytest.mark.parametrize('prior', [None, 'native-ready', 'unknown', 'failed', 'unavailable', 'cancelled', 'rejected'])
@pytest.mark.parametrize('platform', ['win32', 'linux'])
async def test_native_install_keeps_original_operation_and_does_not_replace_host(tmp_path, monkeypatch, prior, platform):
    import copy
    from amplifier_web import consumer_online_windows
    if platform == 'linux':
        from amplifier_web import consumer_online_setup as consumer_online_windows
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    delivery = {'recipe': native_recipe(sequence=4)}
    manager.running_identity.update({key: delivery['recipe'][key] for key in ('version', 'revision')})
    service.state['updates'].update(application={'status': 'current',
        'native': {'status': 'update', 'updateAvailable': True}, 'consumerBundle': delivery},
        appAvailable=False, error='Independent component result', applicationIntent=None)
    if prior:
        service.state['updates']['nativeUpdate'] = {'requestId': 'original', 'operation': 'a' * 32,
            'status': prior, 'readyToExit': prior == 'native-ready'}
    before = copy.deepcopy(service.state['updates'])
    prepare = AsyncMock(return_value={'status': 'native-ready', 'readyToExit': True,
        'requestSha256': 'c' * 64, 'message': 'Ready', 'root': 'PRIVATE should never be projected'})
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', prepare, raising=False)
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(app_updates, 'native_application', lambda *args, **kwargs: {'status': 'update'})
    forbidden = AsyncMock(side_effect=AssertionError('Native intent cannot replace or stop host work'))
    service_update = AsyncMock()
    monkeypatch.setattr(manager, 'install_checked', service_update)
    monkeypatch.setattr(manager, 'app', forbidden)
    monkeypatch.setattr(app_updates, 'stage', forbidden)
    monkeypatch.setattr(app_updates, 'activate', forbidden)
    try:
        await manager.command('install', command_id='b' * 32)
        state = service.state['updates']
        if prior in {'native-ready', 'unknown'}:
            prepare.assert_not_awaited()
            assert state['nativeUpdate'] == before['nativeUpdate']
        else:
            prepare.assert_awaited_once_with(manager.home, delivery, 'recommended', 'b' * 32)
            assert state['nativeUpdate']['requestId'] == 'b' * 32
            assert state['nativeUpdate']['requestSha256'] == 'c' * 64
            assert state['nativeUpdate']['readyToExit']
        assert state['application'] == before['application']
        assert state['applicationIntent'] == {'id': 'b' * 32, 'scope': 'whole'}
        assert state['error'] == before['error']
        assert not state.get('pendingApp') and not work_paused(service.state)
        assert 'PRIVATE' not in json.dumps(state['nativeUpdate'])
        forbidden.assert_not_awaited()
        service_update.assert_awaited_once()
        assert not service.runtime.sent and not service.runtime.started
    finally:
        await service.close()


@pytest.mark.parametrize('before_extractor', [True, False])
async def test_cancelled_native_preparation_only_blocks_uncertain_extractor(tmp_path, monkeypatch, before_extractor):
    from amplifier_web import consumer_online_windows
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    service.state['updates'].update(application={'status': 'current',
        'native': {'status': 'update', 'updateAvailable': True},
        'consumerBundle': {'recipe': native_recipe(sequence=4)}}, appAvailable=False)
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(app_updates, 'native_application', lambda *args, **kwargs: {'status': 'update'})
    monkeypatch.setattr(manager, 'install_checked', AsyncMock())
    manager.running_identity.update({key: service.state['updates']['application']['consumerBundle']['recipe'][key]
                                     for key in ('version', 'revision')})
    error = consumer_online_windows.NativePreparationCancelled if before_extractor else asyncio.CancelledError
    prepare = AsyncMock(side_effect=error)
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', prepare)
    try:
        with pytest.raises(asyncio.CancelledError):
            await manager.command('install', command_id='b' * 32)
        result = service.state['updates']['nativeUpdate']
        assert result['status'] == ('cancelled' if before_extractor else 'unknown')
        assert result['operation'] == 'b' * 32 and not result['readyToExit']
        assert not service.state['updates'].get('pendingApp') and not work_paused(service.state)
    finally:
        await service.close()


@pytest.mark.parametrize('terminal', ['failed', 'unavailable', 'cancelled', 'rejected', 'installed'])
async def test_native_check_preserves_confirmed_refusal_without_a_stage(tmp_path, monkeypatch, terminal):
    from amplifier_web import consumer_online_windows
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    original = {'operation': 'a' * 32, 'requestId': 'first', 'status': terminal,
                'readyToExit': False, 'message': 'The installed app was kept.'}
    service.state['updates']['nativeUpdate'] = dict(original)
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    observe = AsyncMock(side_effect=AssertionError('No stage is required for a pre-effect refusal'))
    monkeypatch.setattr(consumer_online_windows, 'observe_native_update', observe)
    try:
        await app_updates.observe_native_update(manager)
        assert service.state['updates']['nativeUpdate'] == original
        observe.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.parametrize('unavailable', ['headless', 'unchecked', 'host-update', 'host-restart'])
@pytest.mark.parametrize('platform', ['win32', 'linux'])
async def test_whole_install_waits_for_exact_host_and_never_adds_a_desktop(tmp_path, monkeypatch, unavailable, platform):
    from amplifier_web import consumer_online_windows
    if platform == 'linux':
        from amplifier_web import consumer_online_setup as consumer_online_windows
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    application = {'status': 'current', 'native': {'status': 'update', 'updateAvailable': True},
                   'consumerBundle': {'recipe': native_recipe(sequence=4)}}
    if unavailable == 'headless':
        application.pop('native')
    elif unavailable == 'unchecked':
        application['native']['status'] = 'not_checked'
    service.state['updates'].update(application=application, appAvailable=unavailable == 'host-update')
    monkeypatch.setattr(manager, 'awaiting_restart', lambda: unavailable == 'host-restart')
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform=platform))
    monkeypatch.setattr(manager, 'install_checked', AsyncMock())
    prepare = AsyncMock(side_effect=AssertionError('No download or extraction'))
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', prepare, raising=False)
    try:
        await manager.command('install', command_id='b' * 32)
        request = service.state['updates'].get('nativeUpdate')
        if unavailable in {'headless', 'host-restart'}:
            assert request is None
        else:
            assert request['status'] == ('waiting-for-service' if unavailable == 'host-update' else 'unavailable')
            assert not request['readyToExit']
        prepare.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.parametrize('change', ['channel', 'recipe', 'host', 'removed', 'current', 'closed'])
@pytest.mark.parametrize('platform', ['win32', 'linux'])
async def test_saved_desktop_update_never_retargets_or_creates_an_absent_app(tmp_path, monkeypatch, change, platform):
    from amplifier_web import consumer_online_windows
    if platform == 'linux':
        from amplifier_web import consumer_online_setup as consumer_online_windows
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service); service.update_manager = manager
    delivery = {'recipe': native_recipe()}
    state = service.state['updates']
    state.update(application={'consumerBundle': delivery, 'native': {'status': 'update'}})
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform=platform))
    manager.running_identity.update({key: delivery['recipe'][key] for key in ('version', 'revision')})
    state['nativeUpdate'] = app_updates.native_update_request(manager, 'browser-request')
    original = state['nativeUpdate']
    if change == 'channel':
        service.state['settings']['updates']['channel'] = 'preview'
    elif change == 'recipe':
        state['pendingApp'] = {'consumerBundle': {'recipe': native_recipe(sequence=9)}}
    elif change == 'host':
        manager.running_identity['revision'] = 'f' * 40
    elif change == 'closed':
        manager.closed = True
    monkeypatch.setattr(app_updates, 'native_application',
        lambda *args, **kwargs: None if change == 'removed' else {'status': 'current'})
    prepare = AsyncMock(side_effect=AssertionError('No desktop extraction'))
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', prepare)
    try:
        await app_updates.stage_native_application(manager)
        result = state['nativeUpdate']
        assert result['requestId'] == original['requestId'] and result['operation'] == original['operation']
        assert result['delivery'] == delivery and result['channel'] == 'recommended'
        assert result['status'] == ('current' if change == 'current' else
                                    'waiting-for-service' if change == 'closed' else 'unavailable')
        prepare.assert_not_awaited()
    finally:
        manager.closed = False
        await service.close()


async def test_whole_update_keeps_intent_through_existing_launcher_settlement(tmp_path, monkeypatch):
    from amplifier_web import consumer_online_windows, windows_launcher_follow as follow
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service); service.update_manager = manager
    delivery = {'recipe': native_recipe()}
    state = service.state['updates']
    state.update(application={'status': 'current', 'consumerBundle': delivery, 'native': {'status': 'update'}},
                 phase='checked', sequence={'stage': 'complete', 'install': False},
                 launcherRefresh={'phase': 'ready', 'app': {'generation': 'e' * 32}})
    manager._active_update_evidence = {'packages': {'fixture-component'}, 'startedAt': 1}
    manager.running_identity.update({key: delivery['recipe'][key] for key in ('version', 'revision')})
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    monkeypatch.setattr(follow, '_WINDOWS', True)
    manager._launcher_follow = follow._Follow(phase='ready', button_generation='e' * 32)
    monkeypatch.setattr(app_updates, 'native_application', lambda *args, **kwargs: {'status': 'update'})
    prepare = AsyncMock(return_value={'status': 'native-ready', 'readyToExit': True,
        'requestSha256': 'c' * 64, 'message': 'Ready'})
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', prepare)
    try:
        await manager.command('install', command_id='b' * 32)
        assert state['applicationIntent'] == {'id': 'b' * 32, 'scope': 'whole'}
        assert state['sequence']['install']
        assert state['launcherRefresh']['requested'] == {'generation': 'e' * 32}
        await app_updates.stage_native_application(manager)
        prepare.assert_not_awaited()
        state['launcherRefresh'] = {'phase': 'done'}
        await app_updates.stage_native_application(manager)
        await app_updates.stage_native_application(manager)
        prepare.assert_awaited_once_with(manager.home, delivery, 'recommended', 'b' * 32)
    finally:
        await service.close()


@pytest.mark.parametrize('native_status,expected', [
    ('waiting-for-service', 'working'), ('preparing', 'working'), ('native-ready', 'available'),
    ('unknown', 'unverified'), ('installed', 'current'), ('failed', 'current')])
def test_installation_status_preserves_component_failure_and_never_calls_ready_installed(native_status, expected):
    import copy
    from amplifier_web import update_health
    failure = {'kind': 'ecosystem', 'status': 'failed', 'at': 200,
               'reason': 'runtime-source-constraint', 'package': 'protected-provider'}
    state = {'application': {'status': 'current'}, 'items': [], 'phase': 'error',
        'nativeUpdate': {'requestId': 'original', 'operation': 'a' * 32,
                         'status': native_status, 'readyToExit': native_status == 'native-ready'},
        'diagnostics': {'lastFailure': failure, 'batch': {'retry': {'mode': 'changed-inputs'}}}}
    manager = SimpleNamespace(service=SimpleNamespace(state={'updates': state}),
        _active_update_evidence={'packages': ['protected-provider'], 'startedAt': 100})
    before = copy.deepcopy(state['diagnostics'])
    update_health.publish(manager)
    assert state['currentStatus']['status'] == 'protected'
    assert state['currentStatus']['actionRequired'] and state['currentStatus']['component'] == 'protected-provider'
    assert state['diagnostics'] == before
    # Later current health settles the component independently. Desktop ready
    # still describes preparation, and old failed desktop outcomes stay history.
    state.update(phase='checked', diagnostics={}, sequence={'stage': 'complete'}, available=0)
    update_health.publish(manager)
    assert state['currentStatus']['status'] == expected
    assert state['nativeUpdate']['status'] == native_status
    if native_status == 'native-ready':
        assert state['currentStatus']['title'] == 'Reopen Amplifier to finish updating'
        assert state['currentStatus']['action'] is None


@pytest.mark.parametrize('platform,status', [('win32', 'installed'), ('linux', 'current')])
async def test_native_request_check_observes_original_without_replaying(tmp_path, monkeypatch, platform, status):
    from amplifier_web import consumer_online_windows
    if platform == 'linux':
        from amplifier_web import consumer_online_setup as consumer_online_windows
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    service.state['updates']['nativeUpdate'] = {'operation': 'a' * 32, 'requestId': 'first',
        'status': 'unknown', 'readyToExit': False}
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform=platform))
    observe = AsyncMock(return_value={'status': status, 'readyToExit': False,
                                     'message': 'Installed', 'private': 'do not project'})
    monkeypatch.setattr(consumer_online_windows, 'observe_native_update', observe, raising=False)
    forbidden = AsyncMock(side_effect=AssertionError('Observation is not a retry'))
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', forbidden, raising=False)
    try:
        await app_updates.observe_native_update(manager)
        result = service.state['updates']['nativeUpdate']
        assert result == {'operation': 'a' * 32, 'requestId': 'first', 'status': status,
                          'readyToExit': False, 'message': 'Installed'}
        assert not app_updates.native_update_pending(manager)
        if platform == 'linux':
            from test_release_channels import linux_native_recipe
            service.state['updates']['application'] = {'native': {'status': 'update'},
                'consumerBundle': {'recipe': linux_native_recipe()}}
            next_request = app_updates.native_update_request(manager, 'b' * 32)
            assert next_request['status'] == 'waiting-for-service' and next_request['operation'] == 'b' * 32
        observe.assert_awaited_once_with(manager.home, 'a' * 32)
        forbidden.assert_not_awaited()
    finally:
        await service.close()


@pytest.fixture
async def native_completion_owner(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from amplifier_web import consumer_online_windows
    from test_release_channels import native_recipe
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    recipe = native_recipe(sequence=4)
    application = {'id': 'application', 'status': 'current', 'channel': 'recommended',
        'native': {'status': 'update', 'updateAvailable': True},
        'consumerBundle': {'recipe': recipe}}
    original = {'operation': 'a' * 32, 'requestId': 'b' * 32, 'status': 'native-ready',
                'readyToExit': True, 'requestSha256': 'c' * 64, 'channel': 'recommended', 'message': 'Ready'}
    service.state['updates'].update(application=application, items=[application], nativeUpdate=original)
    candidate = {'status': 'complete', 'requestSha256': 'c' * 64, 'receiptSha256': 'd' * 64,
                 'channel': 'recommended', 'recipe': recipe}
    read = Mock(return_value=candidate)
    verify = Mock(return_value={'status': 'installed', 'readyToExit': False,
        'requestSha256': 'c' * 64, 'message': 'Installed', 'private': 'not projected'})
    part = Mock(return_value={'id': 'native-application', 'status': 'current', 'updateAvailable': False,
                              'current': '0.2.0', 'latest': '0.2.0', 'detail': 'Current'})
    monkeypatch.setattr(consumer_online_windows, 'read_native_update_completion', read)
    monkeypatch.setattr(consumer_online_windows, 'verify_native_update_completion', verify)
    monkeypatch.setattr(app_updates, 'native_application', part)
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='win32'))
    forbidden = AsyncMock(side_effect=AssertionError('Completion observation must not run a check or installation'))
    monkeypatch.setattr(manager, 'check', forbidden)
    monkeypatch.setattr(manager, 'app', forbidden)
    monkeypatch.setattr(consumer_online_windows, 'prepare_native_update', forbidden)
    # An unrelated host-maintenance hold must not hide this original completed
    # native operation. It still prevents every ordinary update effect below it.
    monkeypatch.setattr(manager, 'awaiting_restart', lambda: True)
    try:
        yield SimpleNamespace(service=service, manager=manager, original=original, recipe=recipe,
            candidate=candidate, read=read, verify=verify, part=part, forbidden=forbidden)
    finally:
        await service.close()


async def test_native_completion_tick_waits_for_original_then_settles_once(native_completion_owner):
    owner = native_completion_owner
    run = owner.service.instance_id
    owner.read.return_value = None
    for _ in range(3):
        await owner.manager.tick()
    assert owner.read.call_count == 3
    owner.verify.assert_not_called()
    owner.part.assert_not_called()
    assert owner.service.state['updates']['nativeUpdate'] == owner.original
    owner.read.return_value = owner.candidate
    await owner.manager.tick()
    state = owner.service.state['updates']
    assert state['nativeUpdate'] == {**owner.original, 'status': 'installed', 'readyToExit': False, 'message': 'Installed'}
    assert state['application']['native'] == owner.part.return_value
    assert state['items'][0]['native'] == owner.part.return_value
    owner.verify.assert_called_once_with(owner.manager.home, 'a' * 32)
    owner.part.assert_called_once_with(owner.recipe, home=owner.manager.home)
    for _ in range(4):
        await owner.manager.tick()
    assert owner.read.call_count == 4 and owner.verify.call_count == owner.part.call_count == 1
    assert owner.service.instance_id == run and not owner.service.runtime.sent and not owner.service.runtime.started
    assert not work_paused(owner.service.state) and not state.get('pendingApp')
    owner.forbidden.assert_not_awaited()


async def test_native_completion_unknown_keeps_original_without_repeated_scan(native_completion_owner):
    owner = native_completion_owner
    owner.verify.return_value = {'status': 'unknown', 'readyToExit': False,
        'requestSha256': 'c' * 64, 'message': 'Unconfirmed'}
    for _ in range(4):
        await owner.manager.tick()
    assert owner.read.call_count == 4 and owner.verify.call_count == 1
    owner.part.assert_not_called()
    current = owner.service.state['updates']['nativeUpdate']
    assert current['status'] == 'unknown' and current['operation'] == owner.original['operation']
    assert current['requestId'] == owner.original['requestId'] and not current['readyToExit']
    owner.read.return_value = {**owner.candidate, 'receiptSha256': 'e' * 64}
    owner.verify.return_value = {'status': 'installed', 'readyToExit': False,
        'requestSha256': 'c' * 64, 'message': 'Installed'}
    await owner.manager.tick()
    assert owner.verify.call_count == 2 and owner.part.call_count == 1
    assert owner.service.state['updates']['nativeUpdate']['status'] == 'installed'
    owner.forbidden.assert_not_awaited()


@pytest.mark.parametrize('changed', ['channel', 'stage'])
async def test_native_completion_refuses_an_unbound_original(native_completion_owner, changed):
    owner = native_completion_owner
    owner.read.return_value = {**owner.candidate, **({'channel': 'preview'} if changed == 'channel'
                                                    else {'requestSha256': 'f' * 64})}
    await owner.manager.tick()
    owner.verify.assert_not_called()
    owner.part.assert_not_called()
    assert owner.service.state['updates']['nativeUpdate']['status'] == 'unknown'
    assert owner.service.state['updates']['nativeUpdate']['operation'] == owner.original['operation']
    owner.forbidden.assert_not_awaited()


@pytest.mark.parametrize('checked', [False, True])
async def test_native_completion_preserves_installed_fact_after_channel_change(native_completion_owner, checked):
    owner = native_completion_owner
    owner.service.state['settings']['updates']['channel'] = 'preview'
    if checked:
        owner.service.state['updates']['application']['channel'] = 'preview'
    await owner.manager.tick()
    assert owner.service.state['updates']['nativeUpdate']['status'] == 'installed'
    assert owner.part.call_count == int(checked)
    for _ in range(3):
        await owner.manager.tick()
    assert owner.read.call_count == owner.verify.call_count == 1
    owner.forbidden.assert_not_awaited()


@pytest.mark.parametrize('changed', ['request', 'selection'])
async def test_native_completion_rechecks_after_verification_and_before_publication(native_completion_owner, changed):
    import copy
    import threading
    owner = native_completion_owner
    entered, release = threading.Event(), threading.Event()
    result = owner.verify.return_value
    def verify(*args):
        entered.set()
        if not release.wait(5):
            raise TimeoutError('Synthetic verifier was not released')
        return result
    owner.verify.side_effect = verify
    observing = asyncio.create_task(owner.manager.tick())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        async with owner.service.lock:
            if changed == 'request':
                owner.service.state['updates']['nativeUpdate'] = {**owner.original, 'requestId': 'e' * 32}
            else:
                owner.service.state['settings']['updates']['channel'] = 'preview'
                application = owner.service.state['updates']['application']
                application['consumerBundle'] = {'recipe': {**owner.recipe, 'sequence': 5}}
                application['channel'] = 'preview'
            release.set()
            await asyncio.sleep(0)
        await observing
        current = owner.service.state['updates']['nativeUpdate']
        owner.part.assert_not_called()
        if changed == 'request':
            assert current['requestId'] == 'e' * 32 and current['status'] == 'native-ready'
            assert getattr(owner.manager, '_native_completion_observed', None) is None
            # A discarded publication did not poison the exact original witness.
            owner.service.state['updates']['nativeUpdate'] = copy.deepcopy(owner.original)
            await owner.manager.tick()
            assert owner.verify.call_count == 2
        else:
            assert current['status'] == 'installed' and current['channel'] == 'recommended'
            assert owner.service.state['updates']['application']['native']['status'] == 'update'
        owner.forbidden.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(observing, return_exceptions=True)


async def test_native_completion_does_not_reclassify_install_if_comparison_fails(native_completion_owner):
    owner = native_completion_owner
    owner.part.side_effect = ValueError('Synthetic selected comparison unavailable')
    await owner.manager.tick()
    assert owner.service.state['updates']['nativeUpdate']['status'] == 'installed'
    await owner.manager.tick()
    assert owner.read.call_count == owner.verify.call_count == owner.part.call_count == 1


async def test_native_completion_leaves_active_preparation_to_its_owner(native_completion_owner):
    owner = native_completion_owner
    async with owner.manager.lock:
        await owner.manager.tick()
    owner.read.assert_not_called()
    owner.verify.assert_not_called()
    assert owner.service.state['updates']['nativeUpdate'] == owner.original


@pytest.mark.parametrize('error,reason', [
    (RuntimeError('SECRET endpoint credential'), 'unavailable'),
    (TimeoutError('SECRET proxy'), 'timeout'),
    (ValueError('SECRET malformed metadata'), 'invalid_response'),
])
async def test_release_check_keeps_closed_failure_boundary_and_recovery(error,reason,monkeypatch):
    from amplifier_web import release_channels, consumer_updates
    from test_release_channels import recipe, artifact
    selected=recipe('1.2.3')
    monkeypatch.setattr(app_updates,'__version__','1.2.3')
    monkeypatch.setattr(app_updates,'application_state',lambda:{'current':'1.2.3','status':'not_checked','canInstall':True})
    monkeypatch.setattr(consumer_updates,'current_delivery',lambda:{'recipe':selected})
    failing=True
    def resolve(name):
        if failing:raise error
        return {'channel':name,'recipe':selected,'artifact':artifact('recipe.json')}
    monkeypatch.setattr(release_channels,'resolve',resolve)
    result=await app_updates.check()
    assert result['status']=='check_failed'
    assert result['checkStage']=='release_metadata' and result['checkReason']==reason
    assert 'No update was installed' in result['detail']
    if reason == 'invalid_response':
        assert 'Repair or reinstall' in result['detail']
        assert 'Check the connection' not in result['detail']
    else:
        assert 'Check the connection' in result['detail']
    assert 'SECRET' not in json.dumps(result)
    failing=False
    result=await app_updates.check()
    assert result['status']=='current' and result['revision']=='a'*40
    assert 'checkStage' not in result and 'checkReason' not in result

@pytest.mark.parametrize('raw',[b'[]',b'{"tag_name":null}',b'{"schemaVersion":1}'])
async def test_release_check_rejects_malformed_channel_response(raw,monkeypatch):
    from amplifier_web import release_channels
    def resolve(name):
        return release_channels.catalog(release_channels.decode(raw))
    monkeypatch.setattr(release_channels,'resolve',resolve)
    result=await app_updates.check()
    assert result['status']=='check_failed' and result['checkStage']=='release_metadata'
    assert result['checkReason']=='invalid_response'

async def test_release_check_preserves_cancellation(monkeypatch):
    from amplifier_web import release_channels
    def cancel(name):raise asyncio.CancelledError
    monkeypatch.setattr(release_channels,'resolve',cancel)
    with pytest.raises(asyncio.CancelledError):await app_updates.check()

async def test_candidate_isolated_validated_and_busy_host_not_replaced(tmp_path,monkeypatch):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    await service.dispatch('session.create',{})
    manager=UpdateManager(service);service.update_manager=manager
    service.state['updates']['application']={'status':'update','revision':'a'*40,'latest':'v99.0.0'}
    calls=[]
    monkeypatch.setattr(app_updates.shutil,'which',lambda _: '/bin/tool')
    async def process(*args,**kwargs):
        calls.append((args,kwargs))
        synthetic_tool_install(args, kwargs)
        return '99.0.0' if '-c' in args else ''
    monkeypatch.setattr(app_updates,'process',process)
    await app_updates.stage(manager)
    assert calls[0][1]['env']['UV_TOOL_DIR'].startswith(str(tmp_path/'updates/applications'))
    assert service.state['updates']['pendingApp']['revision']=='a'*40
    service._session()['status']='working'
    await app_updates.activate(manager)
    assert len(calls)==2
    assert service.state['updates']['phase']=='app-staged'
    assert not manager.lock.locked()
    assert service.state['updates']['updateAction']['phase']=='ready'
    assert service.state['updates']['updateAction']['canWait'] is True
    await service.close()


@pytest.mark.parametrize('change', ['update-lock', 'closed', 'replacement', 'unknown-handoff', 'target'])
async def test_activation_offer_rechecks_current_owners_after_waiting_to_publish(tmp_path, monkeypatch, change):
    from amplifier_web.update_restart import target
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    await service.dispatch('session.create',{})
    service._session()['status']='working'
    manager=UpdateManager(service);service.update_manager=manager
    state=service.state['updates']
    state.update(phase='app-staged',application={'canInstall':True},pendingApp={
        'revision':'a'*40,'generation':'b'*32,'attemptId':'c'*32})
    original=target(manager)
    entered,complete=asyncio.Event(),asyncio.Event()
    async def finish(*args,**kwargs):
        await manager.publish()
        assert state['updateAction']['phase']=='unavailable'
        entered.set()
        await complete.wait()
    monkeypatch.setattr(app_updates,'_activate',finish)
    activation=asyncio.create_task(app_updates.activate(manager))
    try:
        await asyncio.wait_for(entered.wait(),2)
        async with service.lock:
            complete.set()
            await asyncio.sleep(0)
            assert not manager.lock.locked() and not activation.done()
            if change=='update-lock':await manager.lock.acquire()
            elif change=='closed':manager.closed=True
            elif change=='replacement':state['pendingReplacement']={'attemptId':'unknown'}
            elif change=='unknown-handoff':manager._manual_handoff_commit_unknown=True
            else:state['pendingApp']={**state['pendingApp'],'generation':'d'*32}
        await activation
        offer=state['updateAction']
        assert offer['canWait'] is (change=='target')
        assert offer['phase']==('ready' if change=='target' else
                                'applying' if change=='replacement' else 'unavailable')
        assert load_saved_state(service.db)['updates']['updateAction']==offer
        # A delayed old button cannot borrow the refreshed candidate or bypass
        # any current owner merely because a previously prepared target existed.
        with pytest.raises(AppError):
            await service.dispatch('updates.waitForIdle',original,command_id='late-wait')
        assert not (state.get('drain') or {}).get('waitForIdle')
    finally:
        complete.set()
        if manager.lock.locked():manager.lock.release()
        await asyncio.gather(activation,return_exceptions=True)
        await service.close()


@pytest.mark.parametrize('publication_fails',[False,True])
async def test_activation_completion_keeps_original_rejection(tmp_path,monkeypatch,publication_fails):
    from amplifier_web.update_restart import RestartRejected
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    await service.dispatch('session.create',{})
    service._session()['status']='working'
    manager=UpdateManager(service);service.update_manager=manager
    state=service.state['updates']
    state.update(phase='app-staged',application={'canInstall':True},pendingApp={
        'revision':'a'*40,'generation':'b'*32,'attemptId':'c'*32})
    rejected=RestartRejected('Original activation rejection')
    async def refuse(*args,**kwargs):
        await manager.publish()
        if publication_fails:
            def fail():raise OSError('Publication failed')
            monkeypatch.setattr(manager,'_derive_state',fail)
        raise rejected
    monkeypatch.setattr(app_updates,'_activate',refuse)
    try:
        with pytest.raises(RestartRejected) as observed:
            await app_updates.activate(manager)
        assert observed.value is rejected and not manager.lock.locked()
        if not publication_fails:
            assert state['updateAction']['canWait'] is True
    finally:
        await service.close()


@pytest.mark.parametrize('scope', [None, 'app', 'whole'])
async def test_safe_update_activates_its_prepared_candidate_without_chasing_a_new_release(tmp_path, monkeypatch, scope):
    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    state = service.state['updates']
    candidate = {'revision': 'a' * 40, 'latest': 'v99.0.0',
                 'generation': 'b' * 32, 'attemptId': 'c' * 32}
    state.update(phase='app-staged', pendingApp=candidate,
        application={'status': 'update', 'revision': 'd' * 40, 'latest': 'v100.0.0'},
        drain={'safeUpdate': True, 'phase': 'waiting', 'attemptId': 'pause',
               'target': {key: candidate[key] for key in ('revision', 'generation', 'attemptId')},
               'workers': {}, 'messages': []})
    if scope:
        state['applicationIntent'] = {'id': 'selected-update', 'scope': scope}
    from amplifier_web.updates import new_work_paused
    assert not new_work_paused(service.state)
    manager._update_health_initial = False
    monkeypatch.setattr(manager, 'check_due', lambda: 'start')
    activated = []
    async def forbidden(*args, **kwargs):
        pytest.fail('An explicit safe wait must keep the already prepared candidate')
    async def activate(*args, **kwargs):
        activated.append(dict(state['pendingApp']))
    monkeypatch.setattr(manager, 'check', forbidden)
    monkeypatch.setattr(app_updates, 'stage', forbidden)
    monkeypatch.setattr(app_updates, '_activate', activate)
    try:
        await manager.tick()
        assert activated == [candidate]
        assert state['pendingApp'] == candidate
    finally:
        await service.close()


@pytest.mark.skipif(__import__('os').name != 'posix', reason='POSIX conversation compatibility')
@pytest.mark.parametrize('case', ['ready', 'bad-marker', 'changed-generation', 'missing-runtime', 'other-profile', 'incumbent-also-broken', 'candidate-only-broken'])
async def test_app_stage_only_selects_a_candidate_that_can_reopen_its_retained_worker(tmp_path, monkeypatch, case):
    from amplifier_web import app_worker_qualification as qualification
    from amplifier_web.runtime_environment import project_path, receipt_directory

    service = AppService(tmp_path, Runtime(), workspace=tmp_path)
    manager = UpdateManager(service)
    service.update_manager = manager
    generation = 'c' * 32
    receipt = receipt_directory(tmp_path, generation)
    receipt.mkdir(parents=True)
    (manager.directory / 'active.json').write_text(json.dumps({'current': generation}))
    packages = ['amplifier-module-loop-live', 'amplifier-module-context-simple'] if case != 'other-profile' else ['custom-loop']
    (receipt / 'runtime-installed.json').write_text(json.dumps([{'name': n} for n in packages]))
    project = project_path(tmp_path, generation)
    interpreter = project / '.venv/bin/python'
    interpreter.parent.mkdir(parents=True)
    if case != 'missing-runtime':
        interpreter.touch()
    service.state['updates']['application'] = {'status': 'update', 'revision': 'a' * 40, 'latest': 'v99.0.0'}
    monkeypatch.setattr(app_updates.shutil, 'which', lambda _: '/bin/tool')

    async def install(*args, **kwargs):
        synthetic_tool_install(args, kwargs)
        if 'install' in args:
            site = Path(kwargs['env']['UV_TOOL_DIR']) / 'amplifier-unified/lib/python3.13/site-packages'
            (site / 'amplifier_web').mkdir()
        return '99.0.0' if '-c' in args else ''

    checks = []
    async def run_worker(*args, env, cwd, timeout):
        checks.append(args)
        assert args[0] == interpreter
        assert args[-3:] == ('--tool-registration', 'retained', '--compare-startup')
        assert set(env) == {'HOME', 'PATH', 'TMPDIR'} and Path(cwd).is_relative_to(manager.directory)
        if case == 'incumbent-also-broken' or (case == 'candidate-only-broken' and len(checks) == 1):
            return json.dumps({'startupFailed': '9' * 64, 'attempt': 1})
        if case == 'changed-generation':
            (manager.directory / 'active.json').write_text('{}')
        return json.dumps({'workerStarts': 2, 'resumed': case != 'bad-marker', 'toolCalls': 0,
                           'modelCalls': 0, 'registration': 'retained', 'sharedRegistryUnchanged': True,
                           'productionHistoryTouched': False})

    monkeypatch.setattr(app_updates, 'process', install)
    monkeypatch.setattr(qualification, 'process', run_worker)
    try:
        if case in {'ready','other-profile','missing-runtime','incumbent-also-broken'}:
            await app_updates.stage(manager)
            assert service.state['updates']['pendingApp']['latest'] == 'v99.0.0'
            marker, = manager.directory.glob('applications/*/*/validated.json')
            validated = json.loads(marker.read_text())
            assert validated['retainedWorker'] == qualification.prepared(tmp_path)
            if case in {'other-profile','missing-runtime'}:
                assert not checks and validated['retainedWorkerResult'] is None
            else:
                assert validated['retainedWorkerResult']['status'] == ('ready' if case == 'ready' else 'pre-existing-startup-failure')
                assert len(checks) == (1 if case == 'ready' else 2)
        else:
            with pytest.raises(ValueError, match='conversation'):
                await app_updates.stage(manager)
            assert not service.state['updates'].get('pendingApp')
            assert not list(manager.directory.glob('applications/*/*/validated.json'))
        assert not service.state['updates'].get('pendingReplacement')
    finally:
        await service.close()


async def test_app_activation_rechecks_a_worker_generation_prepared_after_staging(tmp_path, monkeypatch):
    from amplifier_web import app_worker_qualification as qualification
    service, manager, _ = await prepared_activation(tmp_path, monkeypatch)
    selection = {'generation': 'f' * 32, 'project': 'freshly-prepared', 'installedSha256': 'e' * 64, 'readiness': 'prepared'}
    monkeypatch.setattr(qualification, 'prepared', lambda _: selection)
    check = AsyncMock(side_effect=ValueError('conversation compatibility'))
    monkeypatch.setattr(qualification, 'qualify', check)
    try:
        with pytest.raises(ValueError, match='conversation compatibility'):
            await app_updates.activate(manager)
        check.assert_awaited_once()
        assert check.await_args.args[-1] == selection
        assert not service.state['updates'].get('pendingReplacement')
    finally:
        await service.close()


async def test_unvalidated_app_cannot_replace_installed_host(tmp_path):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    service.state['updates']['pendingApp']={'revision':'a'*40}
    with pytest.raises(ValueError,match='validation'):await app_updates.activate(manager)
    await service.close()


async def test_activation_queued_across_shutdown_snapshot_does_not_discover_or_install(tmp_path, monkeypatch):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    revision='a'*40
    service.state['updates']['pendingApp']={'revision':revision,'latest':'v99.0.0'}
    marker=manager.directory/'applications'/revision/'validated.json'
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({'revision':revision,'version':'99.0.0'}))
    start=asyncio.Event()
    target=AsyncMock(side_effect=AssertionError('closed host must not discover an installation target'))
    installer=AsyncMock(side_effect=AssertionError('closed host must not install an application update'))
    monkeypatch.setattr(app_updates,'installed_target',target)
    monkeypatch.setattr(app_updates,'process',installer)

    async def queued_activation():
        await start.wait()
        await app_updates.activate(manager)

    await service.runtime_lifecycle_lock.acquire()
    activation=asyncio.create_task(queued_activation())
    await asyncio.sleep(0)
    shutdown=asyncio.create_task(service.close())
    await asyncio.sleep(0)
    assert service.closed and not shutdown.done()
    start.set()
    with pytest.raises(RuntimeError,match='host is closing'):
        await activation
    target.assert_not_awaited()
    installer.assert_not_awaited()
    service.runtime_lifecycle_lock.release()
    await asyncio.wait_for(shutdown,3)


@pytest.mark.parametrize("marker_kind", ["missing", "corrupt-json", "list", "null", "number", "string",
                                        "wrong-revision", "parent-is-file"])
async def test_invalid_validation_marker_fails_before_activation_side_effects(tmp_path, monkeypatch, marker_kind):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    revision='a'*40
    service.state['updates']['pendingApp']={'revision':revision,'latest':'v99.0.0'}
    marker=manager.directory/'applications'/revision/'validated.json'
    contents={'corrupt-json':'{','list':'[]','null':'null','number':'42','string':'"text"',
              'wrong-revision':json.dumps({'revision':'b'*40,'version':'99.0.0'})}
    if marker_kind=='parent-is-file':
        marker.parent.parent.mkdir(parents=True,exist_ok=True)
        marker.parent.write_text('not a directory')
    elif marker_kind in contents:
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text(contents[marker_kind])
    target=AsyncMock(side_effect=AssertionError('must not inspect an installation for an invalid marker'))
    process=AsyncMock(side_effect=AssertionError('must not install or restart for an invalid marker'))
    close=AsyncMock()
    monkeypatch.setattr(app_updates,'installed_target',target)
    monkeypatch.setattr(app_updates,'process',process)
    monkeypatch.setattr(service.runtime,'close',close)
    try:
        with pytest.raises(ValueError,match='must pass isolated validation'):
            await app_updates.activate(manager)
        target.assert_not_awaited()
        process.assert_not_awaited()
        close.assert_not_awaited()
        assert service.state['updates']['phase']!='activating'
        assert not (manager.directory/'previous-app.json').exists()
    finally:
        await service.close()


async def test_development_host_cannot_overwrite_global_uv_tool(tmp_path,monkeypatch):
    monkeypatch.setattr(app_updates.shutil,'which',lambda name: str(tmp_path/'bin'/name))
    async def process(*args,**kwargs):return str(tmp_path/('bin' if '--bin' in args else 'tools'))
    monkeypatch.setattr(app_updates,'process',process)
    with pytest.raises(ValueError,match='not running from the active uv tool'):
        await app_updates.installed_target()


@pytest.mark.parametrize('slow_read', ['runtime', 'launcher'])
@pytest.mark.parametrize('changed_launcher', [False, True])
async def test_installed_target_keeps_host_responsive_during_payload_reads(tmp_path, monkeypatch,
                                                                         slow_read, changed_launcher):
    import threading
    from amplifier_web import consumer_installation, consumer_updates

    entered, release = threading.Event(), threading.Event()
    python = tmp_path / 'payload/python/python.exe'
    calls = []

    def observe(kind, value):
        calls.append(kind)
        if kind == slow_read:
            entered.set()
            assert release.wait(2), 'The host loop could not run while payload discovery was reading'
        return value

    monkeypatch.setattr(consumer_updates, 'running_runtime',
        lambda home: observe('runtime', SimpleNamespace(python=python)))
    monkeypatch.setattr(consumer_installation, 'installed_target',
        lambda home: observe('launcher', {'python': tmp_path / 'other/python.exe' if changed_launcher else python,
            'launcher': tmp_path / 'amplifier', 'bootstrap': tmp_path / 'bootstrap'}))
    discovery = asyncio.create_task(app_updates.installed_target())
    try:
        async def heartbeat():
            while not entered.is_set():
                await asyncio.sleep(0)
            # The same loop must remain available to health, input and Cancel.
            assert not discovery.done()
            release.set()

        await asyncio.wait_for(heartbeat(), 1)
        if changed_launcher:
            with pytest.raises(ValueError, match='serving payload differs'):
                await discovery
        else:
            assert await discovery == (None, str(tmp_path / 'amplifier'), python,
                {'version': app_updates.__version__, 'installation': str(tmp_path / 'bootstrap'), 'source': None})
        assert calls == ['runtime', 'launcher']
    finally:
        release.set()
        await asyncio.gather(discovery, return_exceptions=True)


async def prepared_activation(tmp_path,monkeypatch):
    # Historical Git receipt: exercises old staged replacements without invoking
    # the modern ordinary release downloader. New archive stages use the helper above.
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: [])
    monkeypatch.setattr(app_updates.components, 'installed_graph', lambda: [{'name':'amplifier-core','version':'1.6.1'}])
    monkeypatch.setattr(app_updates.components, 'read_graph', AsyncMock(return_value=[
        {'name':'amplifier-unified','version':'99.0.0','url':app_updates.SOURCE,'revision':'a'*40}]))
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    service.port=8941
    manager=UpdateManager(service);service.update_manager=manager
    release={'status':'update','revision':'a'*40,'latest':'v99.0.0','attemptId':'d'*32}
    service.state['updates']['pendingApp']=release
    folder=manager.directory/'applications'/release['revision'];folder.mkdir(parents=True)
    (folder/'validated.json').write_text(json.dumps({'revision':release['revision'],'version':'99.0.0'}))
    candidate=folder/'tools/amplifier-unified/bin/python';candidate.parent.mkdir(parents=True);candidate.touch()
    async def target():return '/fixture/uv','/fixture/launcher',Path('/fixture/python'),{'version':'old','source':'file:///actual/previous/source'}
    monkeypatch.setattr(app_updates,'installed_target',target)
    return service,manager,candidate

async def test_manually_launched_host_with_installed_unit_uses_helper_and_termination(tmp_path,monkeypatch):
    service,manager,candidate=await prepared_activation(tmp_path,monkeypatch)
    await service.dispatch('session.create', {})
    calls=[]
    async def process(*args,**kwargs):
        assert service.state['updates']['phase']=='activating'
        calls.append(args)
        return '99.0.0' if '-c' in args else ''
    async def spawn(*args,**kwargs):
        assert service.state['updates']['phase']=='activating'
        assert args[0]==str(candidate)
        result = await service.dispatch('conversation.send', {'text': 'Must not start during restart'})
        assert result['delivery'] == 'queued_for_update' and not service.runtime.sent
        calls.append(('helper',))
    def kill(*args):
        assert service.state['updates']['phase']=='activating'
        calls.append(('terminate',))
    monkeypatch.setattr(app_updates,'process',process)
    monkeypatch.setattr('amplifier_web.deployment_service.managed_unit', lambda home: True)
    monkeypatch.setattr('amplifier_web.deployment_service.current_process_is_unit_managed', lambda home: False)
    monkeypatch.setattr(app_updates.asyncio,'create_subprocess_exec',spawn)
    monkeypatch.setattr(app_updates.os,'kill',kill)
    await app_updates.activate(manager)
    assert calls[-2:]==[('helper',),('terminate',)]
    assert json.loads((manager.directory/'previous-app.json').read_text())['source']=='file:///actual/previous/source'
    assert service.state['updates']['pendingRestart']['version']=='99.0.0'
    await service.close()


@pytest.mark.parametrize("generation", [None, "b"*32])
async def test_windows_activation_keeps_host_and_candidate_before_replacement(tmp_path,monkeypatch,generation):
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    await service.dispatch('session.create', {})
    if generation:
        service.state['updates']['pendingApp']['generation']=generation
    pending=dict(service.state['updates']['pendingApp'])
    before={str(path.relative_to(tmp_path)):path.read_bytes()
            for path in tmp_path.rglob('*') if path.is_file()
            and any(part in {'applications','config'} for part in path.relative_to(tmp_path).parts)}
    target=AsyncMock(side_effect=AssertionError('No target probe, install, promotion or restart is admitted'))
    # This Linux-runnable case exercises the unqualified Windows refusal, not
    # native Task Scheduler identity discovery or supervised-host qualification.
    from unittest.mock import Mock
    owner=Mock(return_value=None)
    monkeypatch.setattr('amplifier_web.windows_service.update_owner',owner)
    monkeypatch.setattr(app_updates,'sys',SimpleNamespace(platform='win32'))
    monkeypatch.setattr(app_updates,'installed_target',target)
    monkeypatch.setattr(app_updates,'process',target)
    monkeypatch.setattr(app_updates.asyncio,'create_subprocess_exec',target)
    monkeypatch.setattr(app_updates.os,'kill',lambda *args: pytest.fail('No Windows signalling'))
    try:
        await app_updates.activate(manager)
        state=service.state['updates']
        assert state['phase']=='error' and state['pendingApp']==pending
        assert 'qualified manual installation handoff' in state['error']
        assert not state.get('pendingRestart') and not state.get('pendingReplacement')
        assert not (manager.directory/'previous-app.json').exists()
        assert not (manager.directory/'restart.py').exists()
        assert not (manager.directory/'application-active.json').exists()
        assert before=={str(path.relative_to(tmp_path)):path.read_bytes()
                       for path in tmp_path.rglob('*') if path.is_file()
                       and any(part in {'applications','config'} for part in path.relative_to(tmp_path).parts)}
        assert manager.diagnostics.state['latest']['phase']=='restart-capability'
        assert manager.diagnostics.state['latest']['errorType']=='RuntimeError'
        assert manager.diagnostics.state['latest']['attemptId']==pending['attemptId']
        owner.assert_called_once_with(manager.home)
        target.assert_not_awaited()
        # Failure is a refused activation, not a host shutdown or a new-work gate.
        result=await service.dispatch('conversation.send',{'text':'Current host remains usable'})
        assert service.runtime.sent and result.get('delivery')!='queued_for_update'
    finally:
        await service.close()


async def test_managed_service_restart_does_not_spawn_a_second_host(tmp_path,monkeypatch):
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    calls=[]
    async def process(*args,**kwargs):
        calls.append(args)
        return '99.0.0' if '-c' in args else ''
    monkeypatch.setattr(app_updates,'process',process)
    monkeypatch.setattr('amplifier_web.deployment_service.current_process_is_unit_managed',lambda home: True)
    monkeypatch.setattr(app_updates.asyncio,'create_subprocess_exec',lambda *args,**kwargs: pytest.fail('managed service must not spawn a helper'))
    monkeypatch.setattr(app_updates.os,'kill',lambda *args: pytest.fail('managed service must not terminate itself'))
    await app_updates.activate(manager)
    from amplifier_web.deployment_service import managed_restart_command
    assert calls[-1]==managed_restart_command()
    assert service.state['updates']['pendingRestart']['version']=='99.0.0'
    await service.close()


async def test_failed_installed_probe_retains_host_and_holds_work_until_verified(tmp_path,monkeypatch):
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    await service.dispatch('session.create', {})
    async def process(*args,**kwargs):return '98.0.0' if '-c' in args else ''
    monkeypatch.setattr(app_updates,'process',process)
    monkeypatch.setattr(app_updates.os,'kill',lambda *args:pytest.fail('The retained host must not be terminated'))
    await app_updates.activate(manager)
    assert service.state['updates']['phase']=='error'
    assert service.state['updates']['pendingApp'] is None
    assert service.state['updates']['pendingReplacement']
    assert work_paused(service.state) and manager.awaiting_restart()
    result = await service.dispatch('conversation.send', {'text': 'Wait for exact installation verification'})
    assert result['delivery'] == 'queued_for_update' and not service.runtime.sent
    await service.close()

@pytest.mark.parametrize('receipt',[
    'private malformed receipt',
    ['private malformed receipt'],
    0,
    {},
    {'version':'0.0.1'},
    {'version':'0.0.1','revision':'a'*40},
])
async def test_invalid_restart_receipt_is_retired_but_uncertain_replacement_stays_held(tmp_path,monkeypatch,receipt):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    service.state['updates']={'phase':'activating','pendingRestart':receipt,'pendingApp':{'revision':'old'},
                              'pendingRelease':'c'*32}
    saves=0
    original_save=service._save
    def save():
        nonlocal saves
        saves+=1
        original_save()
    monkeypatch.setattr(service,'_save',save)
    manager=UpdateManager(service);service.update_manager=manager
    updates=service.state['updates']
    assert updates['phase']=='activating'
    assert updates['pendingRestart'] is None and updates['pendingApp'] is None
    assert updates['pendingReplacement']['unqualified'] is True
    assert updates['pendingRelease']=='c'*32
    assert 'No restart success was inferred' in updates['error']
    assert 'Work remains paused' in updates['detail']
    assert work_paused(service.state) and manager.awaiting_restart()
    repair=manager.diagnostics.state['latest']
    assert repair['phase']=='restart-repair' and repair['status']=='failed' and repair['errorType']=='ValueError'
    assert not any(event['phase'] in {'restart-ack','restart-reconcile'} for event in manager.diagnostics.state['events'])
    assert 'private malformed receipt' not in json.dumps(updates)
    assert saves==1
    saved=load_saved_state(service.db)
    assert saved['updates']['pendingRestart'] is None and saved['updates']['pendingApp'] is None
    assert saved['updates']['pendingReplacement']==updates['pendingReplacement']
    started=[]
    async def allowed():started.append(True)
    for action in ('check','app','install'):
        monkeypatch.setattr(manager,action,allowed)
        await manager.command(action)
    assert started==[]
    await service.close()


async def test_restart_repair_preserves_existing_diagnostic_failure(tmp_path,monkeypatch):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    prior={'phase':'candidate-install','status':'failed','errorType':'RuntimeError'}
    service.state['updates']={'phase':'activating','pendingRestart':{'version':'0.0.1'},
                              'diagnostics':{'attemptId':'b'*32,'kind':'application',
                                             'events':[prior],'lastFailure':prior}}
    saves=0
    original_save=service._save
    def save():
        nonlocal saves
        saves+=1
        original_save()
    monkeypatch.setattr(service,'_save',save)
    manager=UpdateManager(service);service.update_manager=manager
    assert service.state['updates']['phase']=='interrupted'
    assert service.state['updates']['pendingRestart'] is None
    assert not service.state['updates'].get('pendingReplacement')
    assert not work_paused(service.state) and not manager.awaiting_restart()
    assert manager.diagnostics.state['lastFailure']==prior
    repair=manager.diagnostics.state['events'][-1]
    assert repair['phase']=='restart-repair' and repair['attemptId']=='b'*32
    assert saves==1
    saved=load_saved_state(service.db)
    assert saved['updates']['diagnostics']['lastFailure']==prior
    await service.close()

async def test_installed_application_removed_from_pending_updates_but_sources_preserved(tmp_path):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    from amplifier_web import __version__
    app={'id':'application','latest':'v'+__version__,'current':'0.0.1','status':'update'}
    service.state['updates']={'application':app,'items':[app,{'id':'community','status':'update'}],'available':2,'appAvailable':True}
    manager=UpdateManager(service);service.update_manager=manager
    assert service.state['updates']['available']==1
    assert service.state['updates']['items'][0]['status']=='current'
    assert service.state['updates']['items'][1]['status']=='update'
    assert not service.state['updates']['appAvailable']
    await service.close()


async def test_current_version_is_visible_and_saved_before_any_check(tmp_path):
    from amplifier_web import __version__
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    app=service.state['updates']['application']
    assert app['status']=='not_checked' and app['current']==__version__
    assert app['channel']=='recommended'
    saved=load_saved_state(service.db)
    assert saved['updates']['application']['current']==__version__
    await service.close()


@pytest.mark.parametrize('ahead', [True, False])
async def test_installed_ahead_of_release_is_explicit_and_never_tracks_main(monkeypatch, ahead):
    from amplifier_web import __version__, release_channels, consumer_updates
    from test_release_channels import recipe, artifact
    # An older channel release has its older sequence. Reusing the current
    # sequence for different bytes is a publication collision, not a downgrade.
    selected=recipe('0.0.1' if ahead else __version__, sequence=1 if ahead else 2)
    current=recipe(__version__)
    monkeypatch.setattr(release_channels,'resolve',lambda name:{'channel':name,'recipe':selected,'artifact':artifact('recipe.json')})
    monkeypatch.setattr(consumer_updates,'current_delivery',lambda:{'recipe':current})
    monkeypatch.setattr(app_updates,'process',AsyncMock(side_effect=AssertionError('No moving branch lookup')))
    result=await app_updates.check()
    assert result['status']=='current' and result['releaseBehind'] is ahead
    assert result['latest']=='v'+selected['version']
    assert ('newer than' in result['detail']) if ahead else ('up to date for this channel' in result['detail'])
    assert result['publishedAt'] is None  # Recipes bind bytes; no invented publication time.


async def test_restart_preserves_effective_server_overrides_without_saving_them(tmp_path,monkeypatch):
    from amplifier_web.cli import _parse,_server_overrides
    from amplifier_web.deployment import load_server_config,validate_server
    import sys
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    before=load_server_config(tmp_path)
    saved=(tmp_path/'config/server.yaml').read_text()
    service.port=9443
    service.server_config=validate_server({**before,'bind':['127.0.0.1','192.0.2.5'],'port':9443,
        'public_origins':['https://app.example:9443'],'session_ttl_seconds':300,
        'tls':{'method':'ca','cert':'custom-cert.pem','key':'custom-key.pem'}})
    options=app_updates.restart_arguments(manager,'/fixture/launcher')
    monkeypatch.setattr(sys,'argv',options)
    parsed=_parse()
    assert load_server_config(tmp_path,overrides=_server_overrides(parsed))==service.server_config
    assert (tmp_path/'config/server.yaml').read_text()==saved
    assert parsed.workspace==service.default_workspace
    await service.close()


async def test_running_smart_tool_defers_application_activation(tmp_path,monkeypatch):
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    service.state['smartTools']={'operations':[{'id':'tool','status':'running'}]}
    process=AsyncMock(side_effect=AssertionError('must wait for active Smart Tool'))
    monkeypatch.setattr(app_updates,'process',process)
    await app_updates.activate(manager)
    process.assert_not_awaited()
    assert service.state['updates'].get('phase')!='activating'
    await service.close()


async def test_accepted_smart_tool_task_blocks_update_before_operation_record(tmp_path,monkeypatch):
    import asyncio
    from amplifier_web.service import AppError
    service,manager,_=await prepared_activation(tmp_path,monkeypatch)
    started=asyncio.Event();finish=asyncio.Event()
    async def command(*args):
        started.set();await finish.wait()
    service.smart_tools=SimpleNamespace(close=AsyncMock())
    service.smart_canvas=SimpleNamespace(command=command)
    await service.dispatch('smartTools.call',{'id':'fixture','name':'work'},command_id='queued-tool')
    assert manager.busy()
    await started.wait()
    assert manager.busy()
    service.state['updates']['phase']='activating'
    with pytest.raises(AppError,match='update is activating'):
        await service.dispatch('smartTools.call',{'id':'fixture','name':'second'})
    finish.set()
    await asyncio.gather(*service.smart_tool_tasks)
    assert not manager.busy()
    await service.close()


async def test_candidate_probe_is_isolated_from_checkout_and_pythonpath(tmp_path,monkeypatch):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    service.state['updates']['application']={'status':'update','revision':'a'*40,'latest':'v99.0.0'}
    calls=[]
    monkeypatch.setattr(app_updates.shutil,'which',lambda _: '/fixture/uv')
    async def process(*args,**kwargs):
        calls.append(args)
        synthetic_tool_install(args, kwargs)
        return '99.0.0' if '-c' in args else ''
    monkeypatch.setattr(app_updates,'process',process)
    await app_updates.stage(manager)
    assert calls[-1][-3:]==('-I','-c',app_updates.PROBE)
    assert 'is_relative_to(Path(sys.prefix)' in app_updates.PROBE
    await service.close()


async def test_direct_voice_connect_claims_work_under_update_lock(tmp_path,monkeypatch):
    import asyncio
    from amplifier_web.voice import VoiceCall,VoiceError,VoiceService
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    await service.dispatch('session.create',{})
    manager=UpdateManager(service);service.update_manager=manager
    voice=VoiceService(service,api_key='fixture-only',http=object())
    create=AsyncMock(return_value={'id':'fixture','sdp':'answer'})
    monkeypatch.setattr(VoiceCall,'create',create)
    # A request that started before activation but waited for the state lock
    # must still fail before opening a paid provider connection.
    async with service.lock:
        pending=asyncio.create_task(voice.connect('v=0'))
        await asyncio.sleep(0)
        service.state['updates']['phase']='activating'
    with pytest.raises(VoiceError,match='update is activating'):
        await pending
    create.assert_not_awaited()
    assert voice.call is None
    service.state['updates']['phase']='app-staged'
    await voice.connect('v=0')
    assert manager.busy()
    create.assert_awaited_once()
    voice.call.closed=True
    await service.close()


@pytest.mark.parametrize('status,expected',[('queued',True),('sending',True),('submitted',False),('unknown',False)])
async def test_feedback_submission_defers_update(tmp_path,status,expected):
    service=AppService(tmp_path,Runtime(),workspace=tmp_path)
    manager=UpdateManager(service);service.update_manager=manager
    service.state['feedback']={'requests':[{'id':'fixture','status':status}]}
    assert manager.busy() is expected
    await service.close()

async def test_public_release_metadata_needs_no_github_cli(monkeypatch):
    import httpx
    from amplifier_web import app_updates
    monkeypatch.setattr(app_updates.shutil,'which',lambda _:None)
    requests=[]
    class Client:
        def __init__(self,**kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        async def get(self,url,headers):
            requests.append((url,headers))
            return httpx.Response(200,json={'tag_name':'v0.20.101'},request=httpx.Request('GET',url))
    monkeypatch.setattr(httpx,'AsyncClient',Client)
    assert json.loads(await app_updates.github_read('repos/microsoft/amplifier-unified/releases/latest'))['tag_name']=='v0.20.101'
    assert requests[0][0].startswith('https://api.github.com/')
    assert 'Authorization' not in requests[0][1]


async def test_public_release_check_requires_full_metadata_without_account(monkeypatch):
    import httpx
    from amplifier_web import reset
    monkeypatch.setenv('AMPLIFIER_GITHUB_ACCESS', 'anonymous')
    class Client:
        def __init__(self, **kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, url, headers):
            return httpx.Response(403, request=httpx.Request('GET', url))
    monkeypatch.setattr(httpx, 'AsyncClient', Client)
    def redirect_only(timeout):
        pytest.fail('A latest redirect cannot replace complete release metadata')
    monkeypatch.setattr(reset, 'public_release_link', redirect_only, raising=False)  # reset has no such reader now
    monkeypatch.setattr(app_updates, 'process', AsyncMock(side_effect=AssertionError('No authenticated fallback')))
    with pytest.raises(RuntimeError, match='release channel'):
        await app_updates.github_read(f'repos/{app_updates.REPOSITORY}/releases/latest')
    # A contents failure must not accidentally receive release metadata.
    with pytest.raises(RuntimeError, match='release channel'):
        await app_updates.github_read(f'repos/{app_updates.REPOSITORY}/contents/missing', raw=True)


def test_worker_startup_probe_compare_startup_reports_missing_retained_dependency(tmp_path):
    import re
    import subprocess
    import sys
    probe = Path(__file__).resolve().parents[1] / 'amplifier_web/worker_startup_probe.py'
    app_pkg = Path(__file__).resolve().parents[1] / 'amplifier_web'
    env = {'HOME': str(tmp_path), 'PATH': os.defpath, 'TMPDIR': str(tmp_path)}
    if os.name == 'nt':
        env.update(USERPROFILE=str(tmp_path), LOCALAPPDATA=str(tmp_path), TEMP=str(tmp_path), TMP=str(tmp_path),
                   SystemRoot=os.environ.get('SystemRoot', r'C:\Windows'))
    # Create an isolated venv with no ecosystem packages installed (missing amplifier_module_loop_live).
    venv_dir = tmp_path / 'empty-venv'
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv_dir)], check=True)
    venv_python = venv_dir / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    first = subprocess.run(
        [str(venv_python), '-I', '-B', str(probe), str(tmp_path / 'trial-1'),
         '--installed-package', str(app_pkg), '--context', 'context-simple',
         '--tool-registration', 'retained', '--compare-startup'],
        capture_output=True, text=True, env=env, cwd=tmp_path,
    )
    assert first.returncode == 0, first.stderr
    report_one = json.loads(first.stdout)
    assert set(report_one) == {'startupFailed', 'attempt'}
    assert report_one['attempt'] == 1
    assert re.fullmatch(r'[a-f0-9]{64}', report_one['startupFailed'])
    second = subprocess.run(
        [str(venv_python), '-I', '-B', str(probe), str(tmp_path / 'trial-2'),
         '--installed-package', str(app_pkg), '--context', 'context-simple',
         '--tool-registration', 'retained', '--compare-startup'],
        capture_output=True, text=True, env=env, cwd=tmp_path,
    )
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout) == report_one
