"""Both sealed payload formats report the verified base without component builds.

The real archive validation, generation receipt and serving-runtime reader run
here. Process qualification uses the existing synthetic candidate runner; this
is source regression evidence, not a native installation or model acceptance.
"""
import copy
import asyncio
import json
import threading
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_updates, update_sequence, updates
from amplifier_web.host import config as configuration
from test_consumer_channel_runtime import channel, unchanged  # noqa: F401 -- both real payload formats
from test_consumer_updates import stage


BINDINGS = [(f'git+https://github.com/example/{name}@main', digit * 40)
            for name, digit in [('skills', '1'), ('imagegen', '2'), ('context', '3'), ('routing', '4')]]
SOURCES = [update_sequence.git_source(uri) for uri, _ in BINDINGS]


@pytest.fixture
async def packaged(tmp_path, monkeypatch):
    home, candidate, _, _ = await stage(tmp_path, source_bindings=BINDINGS)
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    for name, value in runtime.environment().items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setattr(consumer_updates.sys, 'prefix', str(candidate['prefix']))
    config = configuration.read_config(home, home=home, global_only=True)
    config.settings['config'] = {'providers': [{'module': 'provider-openai', 'config': {'model': 'fixture'}}]}
    monkeypatch.setattr(configuration, 'read_config', lambda *args, **kwargs: config)
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: ({'amplifier-unified'}, copy.deepcopy(SOURCES)))
    consumer_updates._observed_runtime.cache_clear()
    return SimpleNamespace(home=home, candidate=candidate, runtime=runtime, config=config)


def classify(packaged, rows=None):
    return update_sequence.classify(packaged.home, rows or [],
        selection={'sources': copy.deepcopy(SOURCES), 'witness': 'f' * 64})


async def test_four_included_sources_have_their_installed_commits_and_no_missing_environment(packaged):
    rows = classify(packaged)
    assert len(rows) == 4
    assert [row['current'] for row in rows] == [revision for _, revision in BINDINGS]
    assert all(row['kind'] == 'included source' and not row['eligible']
               and row['status'] == 'current' and not row.get('missing') for row in rows)
    assert all(row['channelManaged'] and not row.get('prebuiltUnavailable') for row in rows)
    assert all(row['appSelection'] == 'f' * 64 and row['updateTier'] == 'included' for row in rows)
    assert not (packaged.home / 'runtime').exists()
    assert updates.active_release(packaged.home) == {}


@pytest.mark.parametrize('custom', [False, True])
async def test_complete_zip_check_does_not_query_component_branches_or_registries(packaged, monkeypatch, custom):
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    # The original full-ZIP receipt remains unchanged; its verified base is
    # current independently of custom configuration and without local builds.
    if custom:
        packaged.config.settings['sources'] = {'modules': {'custom': 'git+https://example.invalid/custom@main'}}
    async def close():
        pass
    service = AppService(packaged.home, SimpleNamespace(close=close), workspace=packaged.home)
    manager = updates.UpdateManager(service)
    service.update_manager = manager
    async def application(**kwargs):
        return {'id': 'application', 'kind': 'app', 'status': 'current'}
    async def inventory(**kwargs):
        return update_sequence.classify(packaged.home, [], selection={
            'sources': copy.deepcopy(SOURCES), 'witness': update_sequence.app_selection(packaged.home)['witness']})
    async def forbidden(*args, **kwargs): pytest.fail('Packaged component check contacted a remote source')
    monkeypatch.setattr(app_updates, 'check', application)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr(updates, 'process', forbidden)
    monkeypatch.setattr('amplifier_web.runtime_registry_updates.check', forbidden)
    try:
        await manager.check()
        assert service.state['updates']['error'] is None
        assert all(row['status'] == 'current' and not row['eligible'] for row in manager.inventory)
        assert service.state['updates']['available'] == 0
        assert not service.state['updates'].get('pendingRelease')
        assert not any(row.get('prebuiltUnavailable') for row in manager.inventory)
    finally:
        await service.close()


@pytest.mark.parametrize('change', ['extension', 'provider-source', 'module-override', 'instance-override',
                                  'local-behavior', 'local-profile', 'custom-selected-profile'])
async def test_custom_configuration_does_not_remove_installed_base_inventory(packaged, monkeypatch, change):
    if change == 'extension':
        packaged.config.settings['bundle'] = {'added': {'custom': 'git+https://example.invalid/custom@main'}}
    elif change == 'provider-source':
        packaged.config.settings['config']['providers'][0]['source'] = 'git+https://example.invalid/provider@main'
    elif change == 'module-override':
        packaged.config.settings['sources'] = {'modules': {'provider-openai': '/custom/provider'}}
    elif change == 'instance-override':
        packaged.config.settings['overrides'] = {'openai': {'source': 'git+https://example.invalid/custom@main'}}
    elif change == 'local-behavior':
        packaged.config.settings['bundle'] = {'app': ['/custom/behavior.yaml']}
    elif change == 'local-profile':
        path = packaged.home / 'bundles/work/bundle.yaml'
        path.parent.mkdir(parents=True)
        path.write_text('bundle: {name: work}\n')
    else:
        packaged.config.settings['bundle'] = {'active': 'anchors'}
    rows = classify(packaged)
    assert len(rows) == 4 and not any(row.get('missing') for row in rows)
    assert [row['current'] for row in rows] == [revision for _, revision in BINDINGS]
    assert all(row['status'] == 'current' and not row['eligible'] for row in rows)


async def test_complete_zip_inventory_uses_serving_payload_without_changing_retained_generation(packaged, monkeypatch):
    from amplifier_web.deployment import write_private
    from amplifier_web.runtime_environment import receipt_directory
    generation = 'a' * 32
    write_private(packaged.home / 'updates/active.json', json.dumps({'current': generation}), owned_root=packaged.home)
    write_private(receipt_directory(packaged.home, generation) / 'runtime.lock', 'version=1\n', owned_root=packaged.home)
    write_private(receipt_directory(packaged.home, generation) / 'runtime.toml', '[project]\ndependencies=[]\n', owned_root=packaged.home)
    before = {path: path.read_bytes() for path in (packaged.home / 'updates').rglob('*') if path.is_file()}
    rows = classify(packaged)
    assert len(rows) == 4 and not any(row.get('missing') for row in rows)
    assert all(row.get('channelManaged') and row['status'] == 'current' for row in rows)
    assert [row['current'] for row in rows] == [revision for _, revision in BINDINGS]
    assert all(path.read_bytes() == content for path, content in before.items())


@pytest.mark.parametrize('damage', ['absent-proof', 'receipt-hash', 'payload-file', 'wrong-interpreter'])
async def test_unproven_or_damaged_payload_never_becomes_inventory_authority(packaged, monkeypatch, damage):
    marker = packaged.candidate['folder'] / 'validated.json'
    if damage == 'absent-proof':
        marker.unlink()
    elif damage == 'receipt-hash':
        value = json.loads(marker.read_text())
        value['consumerBundle']['manifestSha256'] = '0' * 64
        marker.write_text(json.dumps(value))
    elif damage == 'payload-file':
        packaged.runtime.python.write_text('changed payload')
    else:
        monkeypatch.setattr(consumer_updates.sys, 'prefix', str(packaged.home / 'other-python'))
    with pytest.raises((OSError, ValueError)):
        classify(packaged)


@pytest.mark.parametrize('missing', ['source', 'package'])
async def test_unrepresented_declarations_refuse_online_preparation(packaged, monkeypatch, missing):
    sources = copy.deepcopy(SOURCES)
    if missing == 'source':
        sources[0]['ref'] = 'another-branch'
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: (
        {'not-in-the-payload'} if missing == 'package' else {'amplifier-unified'}, sources))
    if missing == 'package':
        with pytest.raises(ValueError, match='omits required application packages'):
            update_sequence.classify(packaged.home, [])
    else:
        rows = update_sequence.classify(packaged.home, [])
        assert len(rows) == 5
        base = [row for row in rows if row.get('channelManaged')]
        assert len(base) == 4 and all(row['status'] == 'current' for row in base)
        extra = next(row for row in rows if row['ref'] == 'another-branch')
        assert extra['prebuiltUnavailable'] and extra['missing'] and not extra['eligible']
        assert not (packaged.home / 'runtime').exists()


async def test_missing_custom_content_and_component_update_refuse_before_resolver(packaged, monkeypatch):
    from amplifier_web.consumer_runtime import prebuilt_required, PrebuiltRuntimeUnavailable
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
    from amplifier_web import runtime_environment
    packaged.config.settings['bundle'] = {'app': [str(packaged.home / 'absent-custom-content')]}
    before = copy.deepcopy(packaged.config.settings)
    assert prebuilt_required(packaged.home)
    async def forbidden(*args, **kwargs): pytest.fail('Packaged runtime attempted preparation or a worker spawn')
    monkeypatch.setattr(updates, 'process', forbidden)
    monkeypatch.setattr(runtime_environment, 'stage', forbidden)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    monkeypatch.setattr('amplifier_web.runtime_profiles.ensure', forbidden)
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv',
                        lambda: pytest.fail('Missing content attempted uv resolution'))
    with pytest.raises(PrebuiltRuntimeUnavailable):
        await updates.UpdateManager._validate(SimpleNamespace(home=packaged.home), packaged.home/'absent', 'b'*32)
    manager = RuntimeManager()
    manager.home = packaged.home
    async def emit(*args): pass
    try:
        with pytest.raises(RuntimeStartupError, match='no older runtime was selected'):
            await manager.start({'id': 'custom', 'workspace': str(packaged.home), 'bundle': 'work'}, emit)
        assert not manager.workers and not (packaged.home/'runtime').exists()
        assert packaged.config.settings == before
    finally:
        await manager.close()


async def test_existing_source_row_keeps_its_newer_revision_and_policy(packaged):
    row = {**SOURCES[0], 'id': 'shared:skills', 'kind': 'bundle / module',
           'current': 'a' * 40, 'status': 'local_changes', 'eligible': False}
    rows = classify(packaged, [row])
    assert len(rows) == 4
    assert rows[0] is row and row['current'] == 'a' * 40
    assert row['status'] == 'local_changes' and not row['eligible']


async def test_complete_zip_ambiguous_source_identities_cannot_borrow_old_inventory(tmp_path, monkeypatch):
    # Omitted refs and explicit main share the updater's key but must not guess
    # between different captured commits. The original full ZIP is staged.
    home, candidate, _, _ = await stage(tmp_path, source_bindings=[
        *BINDINGS, (BINDINGS[0][0].removesuffix('@main'), 'e' * 40)])
    runtime = consumer_updates.selected_runtime(candidate['folder'], candidate)
    for name, value in runtime.environment().items():
        monkeypatch.setenv(name, value)
    # Optional-feature discovery reached through project_path uses the serving
    # app home. Bind it to this fixture before testing source-key ambiguity.
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setattr(consumer_updates.sys, 'prefix', str(candidate['prefix']))
    assert consumer_updates.running_runtime().sha256 == runtime.sha256
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: ({'amplifier-unified'}, SOURCES))
    with pytest.raises(ValueError, match='ambiguous source identities'):
        update_sequence.classify(home, [])


async def test_runtime_inventory_uses_real_payload_identity(channel):
    row = {'id': 'runtime:environment', 'kind': 'runtime environment',
           'current': 'old-environment', 'status': 'not_checked', 'eligible': True}
    result = update_sequence.classify(channel.home, [row], selection={
        'sources': [channel.source.copy()], 'witness': 'f' * 64})[0]
    expected = (channel.runtime.manifest['composition']['runtimeInputSha256']
                if 'composition' in channel.runtime.manifest else channel.runtime.sha256)
    assert result['current'] == result['latest'] == expected
    assert result['channelManaged'] and result['channelManifestSha256'] == channel.runtime.sha256
    unchanged(channel)


async def test_repeated_inventory_reuses_payload_proof_across_configuration_changes(packaged, monkeypatch):
    original = consumer_updates.load_runtime
    calls = []
    def load(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(consumer_updates, 'load_runtime', load)
    for _ in range(4):
        assert len(classify(packaged)) == 4
    assert len(calls) == 1
    packaged.config.settings['sources'] = {'modules': {'new': 'git+https://example.invalid/custom@main'}}
    assert len(classify(packaged)) == 4
    assert not any(row.get('missing') for row in classify(packaged))
    assert len(calls) == 1


@pytest.mark.parametrize('indexed', [False, True])
@pytest.mark.parametrize('change', ['unchanged', 'source', 'active-profile'])
async def test_inventory_fences_changes_while_payload_classification_yields(packaged, monkeypatch, indexed, change):
    from amplifier_web import runtime_environment, update_sources
    from amplifier_web.service import AppService

    async def close():
        pass
    service = AppService(packaged.home, SimpleNamespace(close=close), workspace=packaged.home)
    manager = updates.UpdateManager(service)
    service.update_manager = manager
    # Only the preceding cache enumeration is empty; the real classifier,
    # serving proof and configuration witness execute in the worker thread.
    monkeypatch.setattr(updates, 'configured_sources', lambda snapshot: ({}, False))
    async def empty(*args):
        return []
    monkeypatch.setattr(update_sources, 'bindings', empty)
    monkeypatch.setattr(runtime_environment, 'update_inventory', empty)
    started, release = threading.Event(), threading.Event()
    original = update_sequence.classify
    def held(*args, **kwargs):
        result = original(*args, **kwargs)
        started.set()
        if not release.wait(5):
            raise AssertionError('Test did not release classification')
        return result
    monkeypatch.setattr(update_sequence, 'classify', held)
    pending = asyncio.create_task(manager.inventory_sources(indexed=indexed))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        if change == 'source':
            packaged.config.settings['sources'] = {'modules': {'provider-openai': 'git+https://example.invalid/custom@main'}}
        elif change == 'active-profile':
            packaged.config.settings['bundle'] = {'active': 'anchors'}
        release.set()
        if change == 'unchanged':
            assert await pending
            assert (manager.directory / 'inventory-index.json').exists() is indexed
        else:
            with pytest.raises(ValueError, match='selection changed during inventory'):
                await pending
            assert not (manager.directory / 'inventory-index.json').exists()
        assert not (manager.directory / 'inventory.json').exists()
        assert manager.inventory == []
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await service.close()


@pytest.mark.parametrize('custom', ['registered', 'active', 'local', 'provider-pin'])
async def test_channel_base_and_custom_source_have_independent_inventory(channel, custom):
    uri = 'git+https://example.invalid/extension@main'
    if custom == 'registered':
        channel.config.settings['bundle'] = {'added': {'custom': uri}}
    elif custom == 'active':
        channel.config.settings['bundle'] = {'active': 'custom', 'added': {'custom': uri}}
    elif custom == 'local':
        channel.config.settings['bundle'] = {'app': ['/custom/behavior.yaml']}
    else:
        uri = 'git+https://example.invalid/provider@' + 'e' * 40
        channel.config.settings['config']['providers'][0]['source'] = uri
    extension = update_sequence.git_source(uri)
    settings = copy.deepcopy(channel.config.settings)
    rows = update_sequence.classify(channel.home, [
        {'id': 'worker', 'kind': 'runtime dependency', 'package': 'worker',
         'current': '1.0.0', 'status': 'not_checked', 'eligible': True},
    ], selection={'sources': [channel.source.copy(), extension], 'witness': 'f' * 64})
    base = next(row for row in rows if row['id'] == 'worker')
    assert base['current'] == base['latest'] == '2.0.0'
    assert base['channelManaged'] and base['status'] == 'current' and not base['eligible']
    assert base['channelManifestSha256'] == channel.runtime.sha256
    assert 'Existing conversations' in base['detail']
    extra = next(row for row in rows if row.get('url') == extension['url'])
    assert extra['ref'] == extension['ref'] and extra['current'] is None
    assert not extra.get('channelManaged') and extra['prebuiltUnavailable']
    assert extra['status'] == ('pinned' if custom == 'provider-pin' else 'unavailable')
    assert not extra['eligible']
    assert len(rows) == 3
    # Reclassification is not a second inventory owner and must not duplicate
    # the synthetic declaration rows it published on the first observation.
    assert len(update_sequence.classify(channel.home, rows, selection={
        'sources': [channel.source.copy(), extension], 'witness': 'f' * 64})) == 3
    assert channel.config.settings == settings
    unchanged(channel)


@pytest.mark.parametrize('choice', ['pinned', 'local', 'local_changes', 'check_failed', 'fork', 'other-ref', 'smart-tool'])
async def test_channel_inventory_never_substitutes_an_explicit_source_choice(channel, choice):
    row = {**channel.source, 'id': 'choice', 'kind': 'bundle / module',
           'package': 'worker', 'current': 'e' * 40, 'eligible': False, 'status': choice}
    if choice == 'fork':
        row.update(url='https://example.invalid/fork', status='not_checked')
    elif choice == 'other-ref':
        row.update(ref='custom-branch', status='not_checked')
    elif choice == 'smart-tool':
        row.update(kind='smart tool', status='update', eligible=True)
    before = copy.deepcopy(row)
    rows = update_sequence.classify(channel.home, [row], selection={
        'sources': [channel.source.copy()], 'witness': 'f' * 64})
    result = rows[0]
    assert all(result[key] == before[key] for key in ('url', 'ref', 'current', 'package'))
    assert not result.get('channelManaged') and 'channelManifestSha256' not in result
    assert result['status'] == ('unavailable' if choice in {'fork', 'other-ref'} else before['status'])
    assert result['eligible'] is (choice == 'smart-tool')
    unchanged(channel)


@pytest.mark.parametrize('change', ['fork', 'pin', 'failure'])
async def test_changed_row_must_not_reuse_an_earlier_channel_claim(channel, change):
    rows = update_sequence.classify(channel.home, [], selection={
        'sources': [channel.source.copy()], 'witness': 'f' * 64})
    row = rows[0]
    assert row['channelManaged']
    if change == 'fork':
        row['url'] = 'https://example.invalid/fork'
    else:
        row['status'] = 'pinned' if change == 'pin' else 'check_failed'
        row['detail'] = 'Independent source outcome'
    result = update_sequence.classify(channel.home, rows, selection={
        'sources': [channel.source.copy()], 'witness': 'f' * 64})[0]
    assert not result.get('channelManaged') and 'channelManifestSha256' not in result
    assert 'provenance' not in result and result['prebuiltUnavailable']
    assert result['status'] == {'fork': 'unavailable', 'pin': 'pinned', 'failure': 'check_failed'}[change]
    if change != 'fork':
        assert result['detail'] == 'Independent source outcome'


async def test_channel_health_proves_base_without_qualifying_extensions_or_old_workers(channel, monkeypatch):
    from amplifier_web import update_health as health
    channel.config.settings['bundle'] = {'app': ['/custom/behavior.yaml']}
    state = {'phase': 'checked', 'sequence': {'stage': 'complete'},
             'application': {'status': 'current'}, 'items': []}
    manager = SimpleNamespace(home=channel.home, directory=channel.home / 'updates',
        diagnostics=SimpleNamespace(state={}), service=SimpleNamespace(state={'updates': state}), inventory=[])
    def forbidden(*args, **kwargs):
        pytest.fail('Base health consulted an unrelated extension generation or setup record')
    monkeypatch.setattr(health, 'active_evidence', forbidden)
    monkeypatch.setattr(health, 'setup_evidence', forbidden)
    await health.refresh(manager)
    assert manager._active_update_evidence == {'packagedRuntime': {
        'bundleSha256': channel.runtime.sha256,
        'packageCount': len(channel.runtime.manifest['build_inputs']['wheels'])}}
    result = health.projection(manager)
    assert result['status'] == 'current'
    assert 'Custom extensions and existing conversations are checked separately' in result['detail']
    assert 'qualified components are ready' not in result['detail']
    state['items'] = [{'id': 'custom', 'status': 'unavailable', 'prebuiltUnavailable': True}]
    result = health.projection(manager)
    assert result['status'] == 'unchecked' and not result['actionRequired']
    assert 'packaged components match' in result['detail']
    assert 'Custom components are kept separately' in result['detail']
    unchanged(channel)


@pytest.mark.parametrize('boundary', ['source-failure', 'failed-operation', 'replacement',
                                     'restart', 'preparation', 'app-update', 'tool-update'])
def test_packaged_base_proof_cannot_hide_current_failures_or_independent_updates(boundary):
    from amplifier_web import update_health as health
    state = {'phase': 'checked', 'sequence': {'stage': 'complete'},
             'application': {'status': 'current'}, 'items': []}
    if boundary == 'source-failure':
        state['items'] = [{'status': 'check_failed', 'detail': 'Source unavailable'}]
    elif boundary == 'failed-operation':
        state.update(phase='error', error='The current attempt failed.')
    elif boundary == 'replacement':
        state['pendingReplacement'] = {'attemptId': 'a' * 32}
    elif boundary == 'restart':
        state['pendingRestart'] = {'requestStatus': 'uncertain'}
    elif boundary == 'preparation':
        state['diagnostics'] = {'componentPreparation': {'retry': {'mode': 'inspect'}}}
    elif boundary == 'app-update':
        state.update(available=1, appAvailable=True, application={'status': 'update'})
    else:
        state.update(available=1, items=[{'kind': 'smart tool', 'status': 'update'}])
    before = copy.deepcopy(state)
    original = health.current(state)
    observed = health.current(state, {'packagedRuntime': {'bundleSha256': 'f' * 64, 'packageCount': 5}})
    assert observed == original and observed['status'] not in {'current', 'unchecked'}
    assert state == before


@pytest.mark.parametrize('damage', ['missing-proof', 'manifest', 'interpreter'])
async def test_invalid_channel_health_does_not_fall_back_to_an_old_extension_graph(channel, monkeypatch, damage):
    from amplifier_web import update_health as health
    expected = dict(channel.before)
    if damage == 'missing-proof':
        path = channel.candidate['folder'] / 'validated.json'
        path.unlink()
        del expected[path]
    elif damage == 'manifest':
        path = channel.runtime.folder / 'bundle.json'
        path.write_text('{}')
        expected[path] = b'{}'
    else:
        monkeypatch.setattr(consumer_updates.sys, 'prefix', '/different/python')
    manager = SimpleNamespace(home=channel.home, directory=channel.home / 'updates',
        diagnostics=SimpleNamespace(state={}), inventory=[],
        service=SimpleNamespace(state={'updates': {'phase': 'checked', 'sequence': {'stage': 'complete'},
                                                  'application': {'status': 'current'}, 'items': []}}))
    def forbidden(*args, **kwargs):
        pytest.fail('An invalid serving claim borrowed legacy installed proof')
    monkeypatch.setattr(health, 'active_evidence', forbidden)
    monkeypatch.setattr(health, 'setup_evidence', forbidden)
    await health.refresh(manager)
    assert manager._active_update_evidence == {}
    assert health.projection(manager)['status'] == 'unverified'
    # Only the injected fault may differ. Keep the prior graph, active pointer
    # and every other receipt intact; health must not repair or add files.
    assert {path: path.read_bytes() for path in (channel.home / 'updates').rglob('*')
            if path.is_file()} == expected


async def test_channel_health_and_inventory_share_one_payload_verification(channel, monkeypatch):
    from amplifier_web import update_health as health
    original = consumer_updates.load_runtime
    reads = []
    def load(*args, **kwargs):
        reads.append(args[0])
        return original(*args, **kwargs)
    monkeypatch.setattr(consumer_updates, 'load_runtime', load)
    manager = SimpleNamespace(home=channel.home)
    for _ in range(4):
        rows = update_sequence.classify(channel.home, [], selection={
            'sources': [channel.source.copy()], 'witness': 'f' * 64})
        assert rows[0]['channelManaged']
        assert health.packaged_evidence(manager)['packagedRuntime']['bundleSha256'] == channel.runtime.sha256
    assert len(reads) == 1
    unchanged(channel)


def test_nonconsumer_health_still_uses_generation_and_setup_owners(tmp_path, monkeypatch):
    from amplifier_web import update_health as health
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE', raising=False)
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', raising=False)
    assert health.packaged_evidence(SimpleNamespace(home=tmp_path)) is None


async def test_channel_check_reports_extension_limit_without_freezing_base(channel, monkeypatch):
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    channel.config.settings['bundle'] = {'app': ['git+https://example.invalid/extension@main']}
    async def close():
        pass
    service = AppService(channel.home, SimpleNamespace(close=close), workspace=channel.home)
    manager = updates.UpdateManager(service)
    service.update_manager = manager
    async def application(**kwargs):
        return {'id': 'application', 'kind': 'app', 'status': 'current'}
    async def inventory(**kwargs):
        return update_sequence.classify(channel.home, [{
            'id': 'worker', 'kind': 'runtime dependency', 'package': 'worker',
            'current': '1.0.0', 'status': 'not_checked', 'eligible': True}],
            selection=update_sequence.app_selection(channel.home))
    async def forbidden(*args, **kwargs):
        pytest.fail('Read-only packaged check contacted a component resolver')
    monkeypatch.setattr(app_updates, 'check', application)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    monkeypatch.setattr(updates, 'process', forbidden)
    monkeypatch.setattr('amplifier_web.runtime_registry_updates.check', forbidden)
    try:
        await manager.check()
        state = service.state['updates']
        assert state['error'] is None and state['available'] == 0
        assert 'No packaged update covers some custom components' in state['detail']
        assert 'update separately' in state['detail']
        assert state['currentStatus']['status'] == 'unchecked'
        assert not state['currentStatus']['actionRequired']
        base = next(row for row in manager.inventory if row['id'] == 'worker')
        assert base['channelManaged'] and base['status'] == 'current' and base['current'] == '2.0.0'
        extension = next(row for row in manager.inventory if row.get('url') == 'https://example.invalid/extension')
        assert extension['prebuiltUnavailable'] and not extension.get('channelManaged')
        assert not state.get('pendingRelease')
    finally:
        await service.close()
