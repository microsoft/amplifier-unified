"""Older sealed consumers keep their identities without online component builds.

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
               and row['status'] == 'unavailable' and not row.get('missing') for row in rows)
    assert all(row['prebuiltUnavailable'] and not row.get('channelManaged') for row in rows)
    assert all(row['appSelection'] == 'f' * 64 and row['updateTier'] == 'included' for row in rows)
    assert not (packaged.home / 'runtime').exists()
    assert updates.active_release(packaged.home) == {}


@pytest.mark.parametrize('custom', [False, True])
async def test_legacy_sealed_check_does_not_query_component_branches_or_registries(packaged, monkeypatch, custom):
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    # The older full-ZIP format does not become channel-current, but shares
    # the packaged installation's no-online-component-preparation promise.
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
        assert all(row['status'] == 'unavailable' and not row['eligible'] for row in manager.inventory)
        assert service.state['updates']['available'] == 0
        assert not service.state['updates'].get('pendingRelease')
        assert 'No packaged update covers' in service.state['updates']['detail']
    finally:
        await service.close()


@pytest.mark.parametrize('change', ['extension', 'provider-source', 'module-override', 'instance-override',
                                  'local-behavior', 'local-profile', 'custom-selected-profile'])
async def test_custom_configuration_requires_prebuilt_coverage(packaged, monkeypatch, change):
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
    assert len(rows) == 5 and all(row.get('missing') for row in rows)
    assert rows[0]['id'] == 'runtime:environment'
    assert all(row['status'] == 'unavailable' and not row['eligible'] for row in rows)


async def test_selected_component_generation_is_not_reclassified_by_the_serving_payload(packaged, monkeypatch):
    from amplifier_web.deployment import write_private
    from amplifier_web.runtime_environment import receipt_directory
    generation = 'a' * 32
    write_private(packaged.home / 'updates/active.json', json.dumps({'current': generation}), owned_root=packaged.home)
    write_private(receipt_directory(packaged.home, generation) / 'runtime.lock', 'version=1\n', owned_root=packaged.home)
    write_private(receipt_directory(packaged.home, generation) / 'runtime.toml', '[project]\ndependencies=[]\n', owned_root=packaged.home)
    before = {path: path.read_bytes() for path in (packaged.home / 'updates').rglob('*') if path.is_file()}
    rows = classify(packaged)
    assert len(rows) == 4 and all(row.get('missing') for row in rows)
    assert not any(row.get('channelManaged') for row in rows)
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
    rows = update_sequence.classify(packaged.home, [])
    assert rows[0]['id'] == 'runtime:environment'
    assert len(rows) == 5 and all(row.get('missing') for row in rows)
    assert all(row['prebuiltUnavailable'] and not row['eligible'] for row in rows)


async def test_legacy_packaged_custom_start_and_update_refuse_before_resolver(packaged, monkeypatch):
    from amplifier_web.consumer_runtime import prebuilt_required, PrebuiltRuntimeUnavailable
    from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
    from amplifier_web import runtime_environment
    packaged.config.settings['sources'] = {'modules': {'custom': 'git+https://example.invalid/custom@main'}}
    assert prebuilt_required(packaged.home)
    async def forbidden(*args, **kwargs): pytest.fail('Packaged runtime attempted preparation or a worker spawn')
    monkeypatch.setattr(updates, 'process', forbidden)
    monkeypatch.setattr(runtime_environment, 'stage', forbidden)
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', forbidden)
    with pytest.raises(PrebuiltRuntimeUnavailable):
        await updates.UpdateManager._validate(SimpleNamespace(home=packaged.home), packaged.home/'absent', 'b'*32)
    manager = RuntimeManager()
    manager.home = packaged.home
    async def emit(*args): pass
    try:
        with pytest.raises(RuntimeStartupError, match='No packaged update covers'):
            await manager.start({'id': 'custom', 'workspace': str(packaged.home), 'bundle': 'work'}, emit)
        assert not manager.workers and not (packaged.home/'runtime').exists()
    finally:
        await manager.close()


async def test_existing_source_row_keeps_its_newer_revision_and_policy(packaged):
    row = {**SOURCES[0], 'id': 'shared:skills', 'kind': 'bundle / module',
           'current': 'a' * 40, 'status': 'local_changes', 'eligible': False}
    rows = classify(packaged, [row])
    assert len(rows) == 4
    assert rows[0] is row and row['current'] == 'a' * 40
    assert row['status'] == 'local_changes' and not row['eligible']


async def test_repeated_inventory_reuses_payload_proof_but_observes_configuration_changes(packaged, monkeypatch):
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
    assert classify(packaged)[0]['id'] == 'runtime:environment'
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
