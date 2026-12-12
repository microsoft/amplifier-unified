"""Fresh-runtime selection against admitted complete-ZIP and composed payloads.

Only candidate subprocess qualification and the worker transport are synthetic;
composition, serving proof, source admission, startup, inventory and saved
execution binding use their ordinary owners. No model or live installation runs.
"""
import asyncio
import copy
import hashlib
import json
import sys
import zipfile
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_updates, execution_suspension, update_sequence, updates
from amplifier_web.host import config as configuration
from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
from test_consumer_composition import application, complete_host, downloaded_delivery, staged_rows
from test_consumer_updates import fake_runner
from test_runtime_retention import SCRIPT


@pytest.fixture(params=['complete-zip', 'composed'])
async def channel(tmp_path, monkeypatch, request):
    if request.param == 'composed':
        downloads, delivery = downloaded_delivery(tmp_path)
    else:
        # Archive the original complete host fixture, never a composed payload
        # with its marker removed. Ordinary ZIP staging verifies these bytes.
        from amplifier_web.consumer_bundles import manifest_digest
        app, descriptor = application(tmp_path)
        host, manifest = complete_host(tmp_path, app, descriptor, 'linux-x86_64')
        assert 'composition' not in manifest
        downloads = tmp_path / 'amplifier-unified-1.0.0-linux-x86_64.zip'
        with zipfile.ZipFile(downloads, 'x') as archive:
            for path in sorted(host.rglob('*')):
                if path.is_file():
                    archive.write(path, path.relative_to(host).as_posix())
        delivery = {
            'url': consumer_updates.artifacts.SOURCE + '/releases/download/v1.0.0/' + downloads.name,
            'sha256': hashlib.sha256(downloads.read_bytes()).hexdigest(),
            'manifestSha256': manifest_digest(host), 'target': manifest['target']}
    preview = tmp_path / 'preview'
    consumer_updates.stage_payload(downloads, preview, delivery)
    run, _ = fake_runner(staged_rows(preview))
    home = tmp_path / 'home'
    candidate = await consumer_updates.stage_candidate(home, downloads, delivery=delivery,
        version='1.0.0', revision='a' * 40, target='linux-x86_64', run=run)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    assert ('composition' in runtime.manifest) is (request.param == 'composed')
    assert candidate['consumerBundle'] == delivery
    for key, value in runtime.environment().items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setattr(consumer_updates.sys, 'prefix', str(candidate['prefix']))
    config = configuration.read_config(home, home=home, global_only=True)
    config.settings['config'] = {'providers': [{'module': 'provider-openai', 'config': {'model': 'fixture'}}]}
    monkeypatch.setattr(configuration, 'read_config', lambda *args, **kwargs: config)
    source = update_sequence.git_source(runtime.sources[0]['uri'])
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: ({'worker'}, [source.copy()]))
    consumer_updates._observed_runtime.cache_clear()
    # A real prior component generation remains selected for old/custom work.
    old = 'c' * 32
    receipt = home / 'updates/releases' / old
    receipt.mkdir(parents=True)
    for name in ('runtime.toml', 'runtime.lock', 'runtime-installed.json', 'validated.json'):
        (receipt / name).write_text('{}')
    (receipt / 'runtime-project.json').write_text(json.dumps({'project': 'q-' + old}))
    (home / 'updates/active.json').write_text(json.dumps({'current': old}))
    before = {path: path.read_bytes() for path in (home / 'updates').rglob('*') if path.is_file()}
    return SimpleNamespace(home=home, candidate=candidate, runtime=runtime, config=config,
                           source=source, old=old, before=before)


def unchanged(channel):
    assert all(path.read_bytes() == content for path, content in channel.before.items())


@pytest.mark.parametrize('action', ['providers.models', 'providers.testMessage', 'providers.schema'])
async def test_provider_probe_uses_current_package_with_old_generation_retained(channel, monkeypatch, action):
    from amplifier_web.setup import SetupManager

    manager = SetupManager(channel.home)
    monkeypatch.setattr(manager, 'config', lambda workspace: channel.config)
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv',
        lambda: pytest.fail('A fresh provider probe selected the retained component environment'))

    class SelectedProbe(Exception):
        pass

    async def spawn(*command, **kwargs):
        assert command[:2] == (str(channel.runtime.python), '-B')
        assert command[2].endswith('provider_probe.py')
        assert kwargs['env']['AMPLIFIER_CONSUMER_BUNDLE'] == str(channel.runtime.folder)
        assert kwargs['env']['AMPLIFIER_CONSUMER_BUNDLE_SHA256'] == channel.runtime.sha256
        raise SelectedProbe

    monkeypatch.setattr('amplifier_web.probe_process.spawn', spawn)
    with pytest.raises(SelectedProbe):
        await manager.probe(action, {'id': 'openai', 'module': 'provider-openai'}, str(channel.home))
    unchanged(channel)


async def test_explicit_generation_command_keeps_its_qualified_runtime(channel, monkeypatch):
    from amplifier_web import runtime_environment

    project = channel.home / 'qualified-old-generation'
    prepared = []
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv', lambda: 'fixture-uv')
    def prepare(home, generation):
        prepared.append((home, generation))
        return project
    monkeypatch.setattr(runtime_environment, 'prepare_project', prepare)
    command = RuntimeManager()._command(channel.old, home=channel.home)
    assert command[0] == 'fixture-uv'
    assert RuntimeManager.project_path(command) == str(project)
    assert prepared == [(channel.home, channel.old)]
    unchanged(channel)


def classify(channel, rows=None):
    return update_sequence.classify(channel.home, rows or [], selection={
        'sources': [channel.source.copy()], 'witness': 'f' * 64})


async def test_default_inventory_uses_captured_graph_with_old_generation_retained(channel):
    rows = classify(channel, [{'kind': 'runtime dependency', 'id': 'worker', 'package': 'worker',
                              'eligible': True, 'status': 'not_checked', 'current': '1.0.0',
                              'registryManaged': True}])
    assert len(rows) == 2
    assert all(row['channelManaged'] and not row['eligible'] and row['status'] == 'current' for row in rows)
    assert rows[0]['current'] == rows[0]['latest'] == '2.0.0'
    assert rows[1]['current'] == rows[1]['latest'] == 'f' * 40
    assert all(row['channelManifestSha256'] == channel.runtime.sha256 for row in rows)
    unchanged(channel)


@pytest.mark.parametrize('kind', ['local-change', 'smart-tool', 'custom-source'])
async def test_channel_projection_preserves_independent_choices(channel, kind):
    row = {**channel.source, 'id': 'choice', 'kind': 'bundle / module',
           'current': 'e' * 40, 'eligible': True, 'status': 'not_checked'}
    if kind == 'local-change':
        row.update(status='local_changes', eligible=False)
    elif kind == 'smart-tool':
        row['kind'] = 'smart tool'
    else:
        row['url'] = 'https://example.invalid/custom'
    expected = copy.deepcopy(row)
    result = classify(channel, [row])[0]
    if kind == 'smart-tool':
        assert all(result[key] == value for key, value in expected.items())
    else:
        assert result['current'] == expected['current'] and not result['eligible']
        assert result['prebuiltUnavailable']
        assert result['status'] == ('local_changes' if kind == 'local-change' else 'unavailable')
    assert not result.get('channelManaged')
    unchanged(channel)


@pytest.mark.parametrize('choice', ['module-override', 'instance-override', 'provider', 'profile', 'behavior'])
async def test_exact_captured_custom_configuration_selects_prebuilt(channel, choice):
    uri = channel.runtime.sources[0]['uri']
    if choice == 'module-override':
        channel.config.settings['sources'] = {'modules': {'work': uri}}
    elif choice == 'instance-override':
        channel.config.settings['overrides'] = {'work': {'source': uri}}
    elif choice == 'provider':
        channel.config.settings['config']['providers'][0]['source'] = uri
    elif choice == 'profile':
        channel.config.settings['bundle'] = {'added': {'custom': uri}}
    else:
        channel.config.settings['bundle'] = {'app': [uri]}
    manager = RuntimeManager()
    manager.home = channel.home
    assert manager._consumer_runtime(channel.old, home=channel.home,
        session={'id': 'chat', 'workspace': str(channel.home), 'bundle': 'work'}).sha256 == channel.runtime.sha256
    assert all(row.get('channelManaged') for row in classify(channel))
    unchanged(channel)


@pytest.mark.parametrize('choice', ['source-pin', 'missing-alias', 'profile', 'behavior', 'remote-behavior'])
async def test_uncaptured_choices_do_not_downgrade_the_packaged_graph(channel, choice):
    uri = channel.runtime.sources[0]['uri']
    if choice in {'source-pin', 'missing-alias'}:
        channel.config.settings['config']['providers'][0]['source'] = uri.rsplit('@', 1)[0] + '@' + (
            'e' * 40 if choice == 'source-pin' else 'uncaptured-branch')
    elif choice == 'profile':
        channel.config.settings['bundle'] = {'added': {'custom': 'git+https://example.invalid/custom@main'}}
    elif choice == 'remote-behavior':
        channel.config.settings['bundle'] = {'app': [
            'git+https://example.invalid/custom@main#subdirectory=behaviors/support.yaml']}
    else:
        channel.config.settings['bundle'] = {'app': ['/custom/behavior.yaml']}
    settings = copy.deepcopy(channel.config.settings)
    manager = RuntimeManager()
    # Effective source admission belongs to native preparation, independently of
    # selecting this immutable graph. Provider failures retain account identity.
    assert manager._consumer_runtime(channel.old, home=channel.home,
        session={'id': 'chat', 'workspace': str(channel.home), 'bundle': 'work'}).sha256 == channel.runtime.sha256
    rows = classify(channel, [{'kind': 'runtime dependency', 'id': 'worker', 'package': 'worker',
                              'eligible': True, 'status': 'not_checked', 'current': '1.0.0'}])
    assert rows[0]['current'] == '2.0.0'  # Installed base, not every running worker.
    assert rows[0]['channelManaged'] and not rows[0]['eligible']
    assert rows[0]['status'] == 'current'
    assert update_sequence.summary(rows) == {
        'status': 'current', 'available': 0, 'missing': 0, 'protected': 0, 'issues': 0}
    assert channel.config.settings == settings
    unchanged(channel)


async def test_new_captured_configuration_clears_only_derived_unavailability(channel):
    original = copy.deepcopy(channel.config.settings)
    channel.config.settings['sources'] = {'modules': {'custom': 'git+https://example.invalid/custom@main'}}
    rows = classify(channel)
    assert rows and any(row.get('channelManaged') for row in rows)
    channel.config.settings = original
    rows = classify(channel, rows)
    assert all(row.get('channelManaged') and row['status'] == 'current' for row in rows)
    assert not any(row.get('prebuiltUnavailable') or row.get('prebuiltDetail') for row in rows)
    assert update_sequence.summary(rows)['status'] == 'current'
    channel.config.settings['sources'] = {'modules': {'custom': 'git+https://example.invalid/custom@main'}}
    rows = classify(channel, rows)
    assert any(row.get('channelManaged') and row['status'] == 'current' for row in rows)
    unchanged(channel)


async def test_prebuilt_check_skips_component_resolvers_but_checks_independent_tools(channel, monkeypatch):
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    async def close(): pass
    service = AppService(channel.home, SimpleNamespace(close=close), workspace=channel.home)
    manager = updates.UpdateManager(service)
    service.update_manager = manager
    async def application(**kwargs):
        return {'id': 'application', 'kind': 'app', 'status': 'current'}
    async def inventory(**kwargs):
        rows = [{'id': 'worker', 'package': 'worker', 'kind': 'runtime dependency',
                 'current': '1.0.0', 'status': 'not_checked', 'eligible': True, 'registryManaged': True},
                {'id': 'custom', 'kind': 'bundle / module', 'url': 'https://example.invalid/custom',
                 'ref': 'main', 'current': '1' * 40, 'status': 'not_checked', 'eligible': True},
                {'id': 'tool', 'installationId': 'tool', 'kind': 'smart tool',
                 'url': 'https://example.invalid/tool', 'ref': 'main',
                 'current': '1' * 40, 'status': 'not_checked', 'eligible': True}]
        return update_sequence.classify(channel.home, rows, selection=update_sequence.app_selection(channel.home))
    queries = []
    async def remote(*args, **kwargs):
        queries.append(args)
        assert 'https://example.invalid/tool' in args
        return '2' * 40 + '\trefs/heads/main'
    async def registry(*args): pytest.fail('Channel packages must not query a registry')
    monkeypatch.setattr(app_updates, 'check', application)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr(updates, 'process', remote)
    monkeypatch.setattr('amplifier_web.runtime_registry_updates.check', registry)
    try:
        await manager.check()
        assert queries and service.state['updates']['error'] is None, service.state['updates']
        assert [row['id'] for row in manager.inventory if row['status'] == 'update'] == ['tool']
        assert next(row for row in manager.inventory if row['id'] == 'custom')['status'] == 'unavailable'
        assert 'No packaged update covers' in service.state['updates']['detail']
        unchanged(channel)
    finally:
        await service.close()


@pytest.fixture
async def worker(channel, monkeypatch):
    from amplifier_web.runtime_profiles import ensure as real_ensure
    manager = RuntimeManager()
    manager.home = channel.home
    manager.retention.wake = lambda: None
    commands, preparations = [], []
    original_spawn = asyncio.create_subprocess_exec
    async def spawn(*command, **kwargs):
        commands.append((command, kwargs['env'].copy()))
        return await original_spawn(sys.executable, '-c', SCRIPT, **kwargs)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr('amplifier_web.runtime._WINDOWS', False)
    async def ensure(home, generation, session, **kwargs):
        preparations.append(generation)
        pytest.fail('A fresh packaged chat entered component preparation')
    monkeypatch.setattr('amplifier_web.runtime_profiles.ensure', ensure)
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv',
                        lambda: pytest.fail('A packaged worker attempted uv resolution'))
    original_command = manager._command
    def command(generation, **kwargs):
        if kwargs.get('packaged') is not None:
            return original_command(generation, **kwargs)
        return ['custom-generation', generation]
    monkeypatch.setattr(manager, '_command', command)
    async def emit(*args): pass
    session = {'id': 'chat', 'workspace': str(channel.home), 'bundle': 'work'}
    yield SimpleNamespace(manager=manager, commands=commands, preparations=preparations,
                          session=session, emit=emit, real_ensure=real_ensure)
    await manager.close()


async def test_new_default_worker_uses_channel_python_without_leasing_old_generation(channel, worker):
    await worker.manager.start(worker.session, worker.emit)
    row = worker.manager.workers['chat']
    command, environment = worker.commands[0]
    assert command[0] == str(channel.runtime.python)
    assert environment['AMPLIFIER_CONSUMER_BUNDLE_SHA256'] == channel.runtime.sha256
    assert not worker.preparations
    assert row['generation'] is None and row['source_generation'] is None
    assert json.loads(row['generation_lease'].read_bytes())['generation'] is None
    assert row['channel_runtime'] == channel.runtime.sha256 and not row['update_pending']
    assert row['execution_runtime'] == execution_suspension.packaged_binding(channel.home, channel.runtime)
    assert row['start_session']['_executionRuntime'] == row['execution_runtime']
    worker.manager.promote_generation('d' * 32)
    assert not row['update_pending']
    worker.manager.bind_configuration_revision(lambda: 1)
    worker.manager.promote_generation('d' * 32)
    assert row['update_pending']  # A real configuration change still retires it normally.
    unchanged(channel)


async def test_saved_captured_module_edit_recreates_from_prebuilt_without_preparation(channel, worker):
    from amplifier_web.shared_state import mounted_configuration_stamp
    await worker.manager.start(worker.session, worker.emit)
    first = worker.manager.workers['chat']
    folder = channel.home / 'sessions/chat'
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'configuration.json'
    path.write_text('{}')
    first['configurationInputs'] = [str(path)]
    first['configurationStamp'] = mounted_configuration_stamp(channel.home, 'chat', channel.home, extra_paths=[path])
    first['idle'] = True
    path.write_text(json.dumps({'tools': [{'module': 'work', 'source': channel.runtime.sources[0]['uri']}]}))
    await worker.manager.start(worker.session, worker.emit)
    current = worker.manager.workers['chat']
    assert current is not first and first['process'].returncode == 0
    assert not worker.preparations
    assert current['generation'] is None and current['source_generation'] is None
    assert current['channel_runtime'] == channel.runtime.sha256
    assert worker.commands[-1][1]['AMPLIFIER_CONSUMER_BUNDLE_SHA256'] == channel.runtime.sha256
    unchanged(channel)


@pytest.mark.parametrize('retained', ['none', 'unqualified', 'qualified', 'qualified-profile', 'changed-configuration', 'changed-lock', 'changed-graph', 'missing-interpreter'])
async def test_unused_module_alias_never_selects_a_retained_generation(channel, worker, monkeypatch, retained):
    from amplifier_web import runtime_profiles
    from amplifier_web.runtime_environment import project_path, _WINDOWS
    channel.config.settings['sources'] = {'modules': {'custom': 'git+https://example.invalid/custom@main'}}
    monkeypatch.setattr(runtime_profiles, 'ensure', worker.real_ensure)
    async def no_resolution(*args, **kwargs):
        pytest.fail('An uncovered consumer worker attempted package preparation')
    monkeypatch.setattr(updates, 'process', no_resolution)
    selected_generation = channel.old
    if retained == 'none':
        (channel.home / 'updates/active.json').write_text('{}')
    elif retained != 'unqualified':
        receipt = channel.home / 'updates/releases' / channel.old
        project = project_path(channel.home, channel.old)
        # A real local installed-distribution graph; only the subprocess worker
        # is synthetic. Reuse must not copy, synchronize or resolve this graph.
        site = project / ('.venv/Lib/site-packages' if _WINDOWS else '.venv/lib/python3.13/site-packages') / 'retained_worker-1.0.dist-info'
        site.mkdir(parents=True)
        (site / 'METADATA').write_text('Metadata-Version: 2.1\nName: retained-worker\nVersion: 1.0\n')
        python = project / ('.venv/Scripts/python.exe' if _WINDOWS else '.venv/bin/python')
        python.parent.mkdir()
        python.write_text('retained interpreter fixture')
        (receipt / 'runtime-installed.json').write_text(json.dumps([{'name': 'retained-worker', 'version': '1.0'}]))
        (project / 'uv.lock').write_bytes((receipt / 'runtime.lock').read_bytes())
        (receipt / 'profiles-qualified.json').write_text(json.dumps({
            'profiles': ['work'], 'configuration': runtime_profiles.configuration_key(channel.config.settings, channel.home, receipt)}))
        if retained == 'qualified-profile':
            import hashlib
            import shutil
            selected_generation = 'd'*32
            target = receipt.parent / selected_generation
            shutil.copytree(receipt, target)
            copied = project.parent / ('q-' + selected_generation)
            shutil.copytree(project, copied)
            (target / 'runtime-project.json').write_text(json.dumps({'project': copied.name}))
            key = runtime_profiles.configuration_key(channel.config.settings, channel.home, receipt)
            index = channel.home / 'updates/profiles' / (hashlib.sha256(
                json.dumps([channel.old, 'work', key]).encode()).hexdigest() + '.json')
            index.parent.mkdir()
            index.write_text(json.dumps({'generation': selected_generation}))
            (receipt / 'profiles-qualified.json').write_text(json.dumps({'profiles': ['other'], 'configuration': key}))
        elif retained == 'changed-configuration':
            channel.config.settings['sources']['modules']['custom'] += '-changed'
        elif retained == 'changed-lock':
            (project / 'uv.lock').write_text('different lock')
        elif retained == 'changed-graph':
            (site / 'METADATA').write_text('Metadata-Version: 2.1\nName: retained-worker\nVersion: 2.0\n')
        elif retained == 'missing-interpreter':
            python.unlink()
    before = {path: path.read_bytes() for path in (channel.home / 'updates').rglob('*') if path.is_file()}
    await worker.manager.start(worker.session, worker.emit)
    row = worker.manager.workers['chat']
    assert row['generation'] is None and row['source_generation'] is None
    assert row['channel_runtime'] == channel.runtime.sha256 and not worker.preparations
    assert worker.commands[0][0][0] == str(channel.runtime.python)
    assert all(path.read_bytes() == value for path, value in before.items())
    if retained != 'qualified-profile':
        assert not (channel.home / 'updates/profiles').exists()


@pytest.mark.parametrize('operation', ['install', 'validate', 'application'])
async def test_composed_install_refuses_stale_component_candidate_before_effects(channel, monkeypatch, operation):
    from amplifier_web import runtime_environment
    from amplifier_web.consumer_runtime import PrebuiltRuntimeUnavailable
    from amplifier_web.service import AppService
    async def close(): pass
    service = AppService(channel.home, SimpleNamespace(close=close), workspace=channel.home)
    manager = updates.UpdateManager(service)
    service.update_manager = manager
    manager.inventory = [{**channel.source, 'id': 'stale-source', 'kind': 'bundle / module',
                          'current': 'e'*40, 'latest': 'f'*40, 'status': 'update', 'eligible': True}]
    calls = []
    async def application(): calls.append('application')
    async def forbidden(*args, **kwargs): pytest.fail('Consumer component candidate was prepared')
    monkeypatch.setattr(runtime_environment, 'stage', forbidden)
    monkeypatch.setattr(updates, 'process', forbidden)
    monkeypatch.setattr(manager, 'app', application)
    try:
        if operation == 'validate':
            with pytest.raises(PrebuiltRuntimeUnavailable):
                await manager._validate(channel.home / 'not-created', 'b'*32)
        else:
            service.state['updates'].update(phase='available', available=1,
                appAvailable=operation == 'application')
            await manager.install()
            if operation == 'application':
                assert calls == ['application']
            else:
                assert not calls and manager.inventory[0]['status'] == 'unavailable'
                assert not manager.inventory[0]['eligible']
                assert 'No packaged update covers' in service.state['updates']['detail']
        assert set(path.name for path in (channel.home / 'updates/releases').iterdir()) == {channel.old}
        assert not (channel.home / 'not-created').exists()
        assert manager.diagnostics.state.get('batch', {}).get('kind') != 'ecosystem'
        unchanged(channel)
    finally:
        await service.close()


@pytest.mark.parametrize('fault', ['checksum', 'immutable', 'interpreter', 'missing-qualification', 'qualification', 'manifest'])
async def test_invalid_claimed_consumer_evidence_never_authorizes_online_preparation(channel, monkeypatch, fault):
    from amplifier_web import consumer_runtime, runtime_environment
    if fault == 'checksum':
        monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256')
    elif fault == 'immutable':
        monkeypatch.delenv('AMPLIFIER_RUNTIME_IMMUTABLE')
    elif fault == 'interpreter':
        monkeypatch.setattr(consumer_updates.sys, 'prefix', '/different/interpreter')
    elif fault == 'missing-qualification':
        (channel.candidate['folder'] / 'validated.json').unlink()
    elif fault == 'qualification':
        (channel.candidate['folder'] / 'validated.json').write_text('{}')
    else:
        (channel.runtime.folder / 'bundle.json').write_text('{}')
    async def forbidden(*args, **kwargs): pytest.fail('An invalid serving claim reached package preparation')
    monkeypatch.setattr(runtime_environment, 'stage', forbidden)
    manager = SimpleNamespace(home=channel.home)
    with pytest.raises((ValueError, KeyError, OSError)):
        consumer_runtime.prebuilt_required(channel.home)
    with pytest.raises((ValueError, KeyError, OSError)):
        await updates.UpdateManager._validate(manager, channel.home / 'not-created', 'b'*32)
    assert not (channel.home / 'not-created').exists()


@pytest.mark.parametrize('composition', [None, {}, {'schemaVersion': 1}, 'unverified'])
@pytest.mark.parametrize('channel', ['composed'], indirect=True)
async def test_composed_delivery_cannot_fall_back_to_legacy_when_marker_is_missing_or_invalid(channel, composition):
    runtime = copy.copy(channel.runtime)
    runtime.manifest = copy.deepcopy(runtime.manifest)
    if composition is None:
        runtime.manifest.pop('composition')
    else:
        runtime.manifest['composition'] = composition
    with pytest.raises(ValueError, match='composition record'):
        consumer_updates.runtime_delivery(runtime, channel.candidate)
    unchanged(channel)


@pytest.mark.parametrize('tamper', [False, True])
async def test_paused_execution_uses_only_its_original_generation(channel, worker, monkeypatch, tamper):
    binding = execution_suspension.runtime_binding(channel.home, channel.old, channel.old)
    record = {'version': 1, 'state': 'paused', 'epoch': 'saved', 'sessionId': 'chat', 'revision': 1,
              'interruptionRevision': 0, 'runtime': binding, 'frame': {}, 'children': [],
              'envelope': {'session_id': 'chat', 'epoch': 'saved', 'turn': {'continuation': {}}}}
    execution_suspension.save(channel.home, 'chat', record, lambda: None)
    control = execution_suspension.path(channel.home, 'chat').read_bytes()
    monkeypatch.setattr(worker.manager, '_consumer_runtime', lambda *a, **k: pytest.fail('Paused execution was reselected'))
    if tamper:
        (channel.home / 'updates/releases' / channel.old / 'runtime.lock').write_text('changed')
        with pytest.raises(RuntimeStartupError):
            await worker.manager.start(worker.session, worker.emit)
        assert not worker.commands
    else:
        await worker.manager.start(worker.session, worker.emit)
        row = worker.manager.workers['chat']
        assert row['generation'] == row['source_generation'] == channel.old
        assert row['execution_runtime'] == binding and 'channel_runtime' not in row
        assert worker.commands[0][0] == ('custom-generation', channel.old)
        assert 'AMPLIFIER_CONSUMER_BUNDLE' not in worker.commands[0][1]
        unchanged(channel)
    assert execution_suspension.path(channel.home, 'chat').read_bytes() == control
    assert not worker.preparations


@pytest.mark.parametrize('tamper', [None, 'qualification', 'manifest', 'payload', 'foreign-home'])
async def test_paused_package_remounts_original_without_channel_or_component_selection(channel, worker, monkeypatch, tamper):
    binding = execution_suspension.packaged_binding(channel.home, channel.runtime)
    record = {'version': 1, 'state': 'paused', 'epoch': 'saved', 'sessionId': 'chat', 'revision': 1,
              'interruptionRevision': 0, 'runtime': binding, 'frame': {}, 'children': [],
              'envelope': {'session_id': 'chat', 'epoch': 'saved', 'turn': {'continuation': {}}}}
    execution_suspension.save(channel.home, 'chat', record, lambda: None)
    control = execution_suspension.path(channel.home, 'chat').read_bytes()
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', '/another/current/package')
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'f' * 64)
    monkeypatch.setattr(worker.manager, '_consumer_runtime', lambda *a, **k: pytest.fail('Paused package was reselected'))
    if tamper == 'qualification':
        path = channel.candidate['folder'] / 'validated.json'
        value = json.loads(path.read_bytes())
        value['componentDigest'] = 'f' * 64
        path.write_text(json.dumps(value))
    elif tamper == 'manifest':
        (channel.runtime.folder / 'bundle.json').write_text('{}')
    elif tamper == 'payload':
        channel.runtime.python.write_text('changed bytes')
    elif tamper == 'foreign-home':
        monkeypatch.setattr(consumer_updates.generations, 'directory', lambda *a: channel.home / 'different')
    if tamper:
        with pytest.raises(RuntimeStartupError):
            await worker.manager.start(worker.session, worker.emit)
        assert not worker.commands
    else:
        await worker.manager.start(worker.session, worker.emit)
        row = worker.manager.workers['chat']
        assert row['execution_runtime'] == binding
        assert row['generation'] is None and row['source_generation'] is None
        assert worker.commands[0][0][0] == str(channel.runtime.python)
        assert worker.commands[0][1]['AMPLIFIER_CONSUMER_BUNDLE_SHA256'] == channel.runtime.sha256
        unchanged(channel)
    assert execution_suspension.path(channel.home, 'chat').read_bytes() == control
    assert not worker.preparations


async def test_package_resumes_share_one_inventory_and_recheck_original_witness(channel, worker, monkeypatch):
    from amplifier_web import consumer_runtime
    binding = execution_suspension.packaged_binding(channel.home, channel.runtime)
    load, scans = consumer_runtime.load_runtime, []
    def inspect(*args, **kwargs):
        scans.append(args[0])
        return load(*args, **kwargs)
    monkeypatch.setattr(consumer_runtime, 'load_runtime', inspect)
    monkeypatch.setattr(worker.manager, '_consumer_runtime',
        lambda *a, **k: pytest.fail('A saved package must not follow the current channel'))
    async def resume(identity):
        execution_suspension.save(channel.home, identity, {
            'version': 1, 'state': 'paused', 'epoch': 'saved', 'sessionId': identity,
            'revision': 1, 'interruptionRevision': 0, 'runtime': binding, 'frame': {}, 'children': [],
            'envelope': {'session_id': identity, 'epoch': 'saved', 'turn': {'continuation': {}}}}, lambda: None)
        await worker.manager.start({**worker.session, 'id': identity}, worker.emit)
    for identity in ('one', 'two', 'three'):
        await resume(identity)
    assert len(scans) == 1  # Full installation traversal is not per paused chat.
    manifest = channel.runtime.folder / 'bundle.json'
    manifest.write_bytes(manifest.read_bytes())
    await resume('new-witness')
    assert len(scans) == 2  # A replaced manifest cannot borrow the older scan.
    qualification = channel.candidate['folder'] / 'validated.json'
    value = json.loads(qualification.read_bytes())
    value['componentDigest'] = 'f' * 64
    qualification.write_text(json.dumps(value))
    with pytest.raises(RuntimeStartupError):
        await resume('changed-owner')
    assert len(scans) == 2 and len(worker.commands) == 4


async def test_same_app_new_runtime_invalidates_only_existing_inventory_signature(channel, monkeypatch):
    from amplifier_web import update_inventory_index
    manager = SimpleNamespace(home=channel.home, directory=channel.home / 'updates',
                              service=SimpleNamespace(state={'settings': {}}))
    key = update_inventory_index.signature(manager)
    assert update_inventory_index.signature(manager) == key
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'b' * 64)
    assert update_inventory_index.signature(manager) != key
    unchanged(channel)


async def test_repeated_channel_inventory_verifies_payload_once_but_custom_edits_take_effect(channel, monkeypatch):
    load = consumer_updates.load_runtime
    calls = []
    def observe(*args, **kwargs):
        calls.append(args[0])
        return load(*args, **kwargs)
    monkeypatch.setattr(consumer_updates, 'load_runtime', observe)
    assert all(classify(channel)[0]['channelManaged'] for _ in range(4))
    assert len(calls) == 1
    channel.config.settings['sources'] = {'modules': {'work': channel.runtime.sources[0]['uri']}}
    assert all(row.get('channelManaged') for row in classify(channel))
    channel.config.settings['sources']['modules']['work'] = 'git+https://example.invalid/custom@main'
    assert any(row.get('channelManaged') for row in classify(channel))
    assert len(calls) == 1
    unchanged(channel)


@pytest.mark.parametrize('channel', ['composed'], indirect=True)
async def test_same_application_new_runtime_selects_new_captured_source(channel, tmp_path, monkeypatch):
    from amplifier_web import consumer_composition as composition, consumer_bundles as bundles
    from amplifier_web import update_inventory_index
    from test_consumer_composition import application, complete_host, asset
    parent = tmp_path / 'new-runtime'
    parent.mkdir()
    app, descriptor = application(parent)
    host, manifest = complete_host(parent, app, descriptor, 'linux-x86_64')
    sources_file = host / 'runtime/sources.json'
    sources = json.loads(sources_file.read_bytes())
    sources['sources'][0]['revision'] = 'e' * 40
    body = composition._json(sources)
    sources_file.write_bytes(body)
    manifest['files'] = [composition._facts('runtime/sources.json', body)
                         if row['path'] == 'runtime/sources.json' else row for row in manifest['files']]
    (host / 'bundle.json').write_bytes(composition._json(manifest))
    downloads = parent / 'downloads'
    downloads.mkdir()
    runtime_zip = downloads / 'runtime.zip'
    composition.package_runtime(host, app, runtime_zip,
        expected_manifest_sha256=bundles.manifest_digest(host), target='linux-x86_64')
    app_zip = downloads / 'application.zip'
    app_zip.write_bytes(app.read_bytes())
    manifest_file = downloads / 'manifest.json'
    composition.write_manifest(app_zip, runtime_zip, manifest_file)
    recipe = {**channel.candidate['consumerBundle']['recipe'], 'sequence': 2,
              'application': asset(app_zip), 'runtime': asset(runtime_zip), 'manifest': asset(manifest_file)}
    delivery = {'kind': 'composed', 'recipe': recipe, 'target': recipe['target'],
                'manifestSha256': recipe['manifest']['sha256']}
    manager = SimpleNamespace(home=channel.home, directory=channel.home / 'updates',
                              service=SimpleNamespace(state={'settings': {}}))
    key = update_inventory_index.signature(manager)
    assert classify(channel)[0]['current'] == 'f' * 40
    preview = parent / 'preview'
    consumer_updates.stage_payload(downloads, preview, delivery)
    run, _ = fake_runner(staged_rows(preview))
    candidate = await consumer_updates.stage_candidate(channel.home, downloads, delivery=delivery,
        version='1.0.0', revision='a' * 40, target='linux-x86_64', run=run)
    selected = consumer_updates.selected_runtime(candidate['folder'], candidate)
    for name, value in selected.environment().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(consumer_updates.sys, 'prefix', str(candidate['prefix']))
    assert selected.manifest['version'] == channel.runtime.manifest['version']
    assert selected.manifest['source'] == channel.runtime.manifest['source']
    assert selected.sha256 != channel.runtime.sha256
    assert update_inventory_index.signature(manager) != key
    assert classify(channel)[0]['current'] == 'e' * 40
    worker = RuntimeManager()
    worker.home = channel.home
    assert worker._consumer_runtime(channel.old, home=channel.home,
        session={'id': 'new-chat', 'workspace': str(channel.home), 'bundle': 'work'}).sha256 == selected.sha256
    unchanged(channel)


async def test_fresh_channel_replacement_never_enters_retained_runtime(channel, worker):
    from amplifier_web.consumer_runtime import ContentRuntimeUnavailable
    worker.session["bundleReplacement"] = {"bundle": "other"}
    with pytest.raises((ContentRuntimeUnavailable, RuntimeStartupError, ValueError)):
        await worker.manager.start(worker.session, worker.emit)
    assert not worker.commands and not worker.preparations
    unchanged(channel)


@pytest.mark.parametrize('damage', ['checksum', 'composition'])
async def test_fresh_invalid_package_cannot_select_retained_generation(channel, worker, monkeypatch, damage):
    if damage == 'checksum':
        monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', '0' * 64)
    else:
        from amplifier_web.consumer_bundles import manifest_digest
        path = channel.runtime.folder / 'bundle.json'
        manifest = json.loads(path.read_bytes())
        manifest['composition'] = {'schemaVersion': 1}
        path.write_text(json.dumps(manifest))
        # Give the loader the new exact manifest hash so the marker's own
        # validation, not only a checksum mismatch, must refuse this claim.
        monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', manifest_digest(channel.runtime.folder))
    with pytest.raises(RuntimeStartupError):
        await worker.manager.start(worker.session, worker.emit)
    assert not worker.commands and not worker.preparations and not worker.manager.workers
    assert updates.active_release(channel.home)['current'] == channel.old


async def test_existing_packaged_worker_is_not_reselected(channel, worker, monkeypatch):
    await worker.manager.start(worker.session, worker.emit)
    row = worker.manager.workers['chat']
    monkeypatch.setattr(worker.manager, '_consumer_runtime',
                        lambda *a, **k: pytest.fail('Existing worker was reselected'))
    await worker.manager.start(worker.session, worker.emit)
    assert worker.manager.workers['chat'] is row and len(worker.commands) == 1
    unchanged(channel)


@pytest.mark.parametrize("tamper", [False, True])
@pytest.mark.parametrize("placement", ["behavior", "profile"])
async def test_content_worker_and_own_paused_binding_keep_current_base(channel, worker, monkeypatch, tamper, placement):
    from pathlib import Path
    root = channel.home / "synthetic-local"
    root.mkdir()
    (root / "bundle.yaml").write_text("bundle: {name: synthetic-local, version: 1.0.0}\n")
    if placement == "behavior":
        channel.config.settings["bundle"] = {"app": [str(root)]}
    else:
        channel.config.settings["bundle"] = {"added": {"custom": str(root)}}
        worker.session["bundle"] = "custom"
    await worker.manager.start(worker.session, worker.emit)
    row = worker.manager.workers["chat"]
    binding = row["execution_runtime"]
    assert row["channel_runtime"] == channel.runtime.sha256
    assert row["generation"] is None and row["source_generation"] is None
    assert binding["content"][0]["owner"] == "chat"
    assert json.loads(worker.commands[0][1]["AMPLIFIER_RUNTIME_CONTENT"]) == binding["content"]
    await worker.manager.close()
    # Same identity, original package/content; changed original text is not the
    # snapshot a continuation promised. No new source discovery is permitted.
    (root / "bundle.yaml").write_text("bundle: {name: later-local, version: 1.0.0}\n")
    record = {"version": 1, "state": "paused", "epoch": "saved", "sessionId": "chat",
              "revision": 1, "interruptionRevision": 0, "runtime": binding, "frame": {}, "children": [],
              "envelope": {"session_id": "chat", "epoch": "saved", "turn": {"continuation": {}}}}
    execution_suspension.save(channel.home, "chat", record, lambda: None)
    if tamper:
        (Path(binding["content"][0]["root"]) / "bundle.yaml").write_text("tampered")
    manager = RuntimeManager()
    manager.home = channel.home
    manager.retention.wake = lambda: None
    monkeypatch.setattr(manager, "_consumer_content",
                        lambda *a, **k: pytest.fail("Paused content was reselected"))
    try:
        if tamper:
            with pytest.raises((RuntimeStartupError, ValueError)):
                await manager.start(worker.session, worker.emit)
        else:
            await manager.start(worker.session, worker.emit)
            assert manager.workers["chat"]["execution_runtime"] == binding
    finally:
        await manager.close()
    assert execution_suspension.path(channel.home, "chat").exists()
    unchanged(channel)
