"""Build-time source/lock evidence must survive into exact offline inputs."""
from __future__ import annotations

import json
import io
from pathlib import Path
import subprocess
import sys
import tarfile
import zipfile
from types import SimpleNamespace
from contextlib import contextmanager

import pytest
from packaging.requirements import Requirement
from packaging.tags import Tag

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from collect_consumer_inputs import (collect_provider_aliases, collect_unversioned_main_aliases, configuration_coverage,
                                    configuration_settings, freeze_sources, git_spec, observe_sources, prepare_project,
                                    read_configuration, sha256, validate_configuration, validate_overrides)
from materialize_consumer_inputs import acquire_checkout, binding_inputs, download_wheel, materialize, native_wheel, select_packages

SHA = 'a' * 40
URL = 'https://github.com/microsoft/example'
URI = 'git+' + URL + '@main'


def feature_configuration():
    return {'schema_version': 1, 'profiles': ['work', 'anchors'],
            'providers': [{'module': 'provider-example', 'source': URI}],
            'behaviors': [URI + '#subdirectory=behaviors/feature.yaml']}


def test_configuration_keeps_exact_pins_paths_order_and_only_feature_inputs():
    document = feature_configuration()
    document['providers'][0]['source'] = 'git+' + URL + '@' + SHA + '#subdirectory=modules/provider'
    document['behaviors'].append('git+https://github.com/example/another@v2#subdirectory=bundle.md')
    assert validate_configuration(document) == document
    document['providers'][0]['config'] = {'api_key': 'must-not-be-an-input'}
    with pytest.raises(ValueError, match='sources only'):
        validate_configuration(document)


def test_configuration_file_is_bounded_unambiguous_and_not_a_link(tmp_path):
    path = tmp_path / 'configuration.json'
    path.write_text(json.dumps(feature_configuration()))
    assert read_configuration(path) == feature_configuration()
    with pytest.raises(ValueError, match='producer binding'):
        read_configuration(path, expected_sha256='0' * 64)
    link = tmp_path / 'alias'; link.symlink_to(path)
    with pytest.raises(ValueError, match='ordinary'):
        read_configuration(link)
    path.write_text('{"schema_version": 1, "schema_version": 1}')
    with pytest.raises(ValueError, match='repeats'):
        read_configuration(path)
    path.write_text(' ' * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match='large'):
        read_configuration(path)


@pytest.mark.parametrize('change', ['extra', 'duplicate-profile', 'duplicate-provider', 'different-provider-ref',
                                  'duplicate-behavior', 'different-behavior-ref', 'credential', 'path',
                                  'too-many', 'control', 'not-git'])
def test_configuration_refuses_ambiguous_unsafe_and_unbounded_requests(change):
    document = feature_configuration()
    if change == 'extra':
        document['settings'] = {}
    elif change == 'duplicate-profile':
        document['profiles'].append('work')
    elif change in {'duplicate-provider', 'different-provider-ref'}:
        document['providers'].append({**document['providers'][0], 'source': URI if change == 'duplicate-provider' else URI.replace('@main', '@other')})
    elif change in {'duplicate-behavior', 'different-behavior-ref'}:
        document['behaviors'].append(document['behaviors'][0].replace('@main', '@other') if change == 'different-behavior-ref' else document['behaviors'][0])
    elif change == 'credential':
        document['providers'][0]['source'] = 'git+https://token@github.com/example/provider@main'
    elif change == 'path':
        document['providers'][0]['source'] = URI + '#subdirectory=../private'
    elif change == 'too-many':
        document['behaviors'] = ['git+https://github.com/example/repo-' + str(i) for i in range(257)]
    elif change == 'control':
        document['providers'][0]['source'] += '\n'
    elif change == 'not-git':
        document['providers'][0]['source'] = '/private/local/source'
    with pytest.raises(ValueError):
        validate_configuration(document)


def test_configuration_settings_preserve_enabled_defaults_pins_and_exclusions():
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS, app_behaviors, CONTEXT_INTELLIGENCE_BEHAVIOR_URI
    document = feature_configuration()
    document['behaviors'].append(CONTEXT_INTELLIGENCE_BEHAVIOR_URI.replace('@main', '@' + SHA))
    settings = configuration_settings(validate_configuration(document), DEFAULT_BEHAVIORS)
    assert app_behaviors(settings) == document['behaviors']
    assert settings['bundle']['active'] == 'work'
    assert settings['config']['providers'] == [{**document['providers'][0], 'config': {'api_key': 'build-only-unused-placeholder'}}]
    document['behaviors'] = ['git+https://github.com/microsoft/amplifier-bundle-computer-use@main#subdirectory=bundle.md']
    with pytest.raises(ValueError, match='retired'):
        configuration_settings(document, DEFAULT_BEHAVIORS)


def test_configuration_coverage_requires_each_source_and_exact_provider_package():
    config = feature_configuration()
    observed = [{'uri': URI, 'revision': SHA}, {'uri': config['behaviors'][0], 'revision': SHA}]
    packages = [{'name': 'amplifier-module-provider-example', 'uri': URI, 'revision': SHA, 'subdirectory': ''}]
    configuration_coverage(config, observed, packages, {})
    with pytest.raises(ValueError, match='behavior'):
        configuration_coverage(config, observed[:1], packages, {})
    for change in ({'name': 'wrong-package'}, {'revision': 'b' * 40}, {'subdirectory': 'elsewhere'}):
        with pytest.raises(ValueError, match='provider'):
            configuration_coverage(config, observed, [{**packages[0], **change}], {})
    configuration_coverage(config, observed[:1], packages, {config['behaviors'][0]: {'sha256': '1' * 64}})


@pytest.mark.asyncio
async def test_catalog_alias_requires_actual_frozen_resolution_and_selected_wheel(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    calls = []
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    async def resolve(self, uri):
        calls.append(uri)
        return SimpleNamespace(source_root=tmp_path)
    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', resolve)
    def distribution(name):
        if name != 'amplifier-module-provider-example':
            raise module.importlib.metadata.PackageNotFoundError(name)
        return SimpleNamespace(metadata={'Name': name}, read_text=lambda _: json.dumps({
            'url': URL, 'vcs_info': {'vcs': 'git', 'commit_id': SHA}}))
    monkeypatch.setattr(module.importlib.metadata, 'distribution', distribution)
    observed = {}
    frozen = validate_overrides([{'uri': URI, 'revision': SHA, 'reason': 'Shared selected provider'}])
    catalog = {'provider-example': URI, 'provider-absent': 'git+https://github.com/example/absent@main'}
    configuration = feature_configuration()
    configuration['providers'][0]['module'] = 'provider-declared'
    with observe_sources(frozen, observed, frozen=True):
        aliases = await collect_provider_aliases(catalog, configuration, SimpleNamespace(registry_home=tmp_path), observed)
    assert calls == ['git+' + URL + '@' + SHA]
    assert aliases == [{'module': 'provider-example', 'uri': URI, 'package': 'amplifier-module-provider-example',
                        'revision': SHA, 'repository': URL, 'subdirectory': ''}]
    assert observed[URI]['revision'] == SHA
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': 'b' * 40, 'git_url': URL}))
    changed = {}
    with observe_sources({}, changed), pytest.raises(ValueError, match='differs from its selected wheel'):
        await collect_provider_aliases(catalog, configuration, SimpleNamespace(registry_home=tmp_path), changed)


@pytest.mark.asyncio
@pytest.mark.parametrize('ref', ['main', SHA])
async def test_explicit_provider_uses_its_new_collected_commit_without_old_wheel_alias(tmp_path, monkeypatch, ref):
    import collect_consumer_inputs as module
    config = feature_configuration()
    uri = config['providers'][0]['source'] = URI.replace('@main', '@' + ref)
    # Explicit collection can advance a branch beyond the producer's installed
    # old wheel. The final newly materialized wheel must match that collection.
    revision = 'b' * 40 if ref == 'main' else SHA
    observed = [{'uri': uri, 'revision': revision}, {'uri': config['behaviors'][0], 'revision': SHA}]
    monkeypatch.setattr(module.importlib.metadata, 'distribution', lambda *_: pytest.fail('Explicit collection must not borrow an old wheel'))
    assert await collect_provider_aliases({'provider-example': URI}, config, SimpleNamespace(registry_home=tmp_path), {row['uri']: row for row in observed}) == []
    collection = {'profiles': config['profiles'], 'configuration': config, 'app_behaviors': {},
        'authored_sources': observed,
        'packages': [{'name': 'amplifier-module-provider-example', 'uri': uri, 'revision': revision, 'subdirectory': ''}]}
    receipts = {'amplifier-module-provider-example': {'sha256': 'f' * 64, 'revision': revision,
                'repository': URL, 'subdirectory': ''}}
    if uri == URI:
        observed[1]['revision'] = revision
    bindings, _ = binding_inputs(collection, receipts, [], [], {(URL, revision): tmp_path, (URL, SHA): tmp_path})
    assert bindings[uri]['resolved_commit'] == revision


def test_materializer_refuses_missing_or_different_declared_provider_wheel(tmp_path):
    config = feature_configuration()
    collection = {'profiles': config['profiles'], 'configuration': config, 'app_behaviors': {},
        'authored_sources': [{'uri': URI, 'revision': SHA}, {'uri': config['behaviors'][0], 'revision': SHA}],
        'packages': [{'name': 'amplifier-module-provider-example', 'uri': URI, 'revision': SHA, 'subdirectory': ''}]}
    receipt = {'path': 'wheel.whl', 'sha256': 'f' * 64, 'revision': SHA, 'repository': URL,
               'subdirectory': '', 'checkout': str(tmp_path)}
    receipts = {'amplifier-module-provider-example': receipt}
    bindings, sources = binding_inputs(collection, receipts, [], [], {(URL, SHA): tmp_path})
    assert bindings[URI] == {'wheel_sha256': 'f' * 64, 'resolved_commit': SHA}
    assert sources['profiles'] == config['profiles']
    for bad in ({}, {'wrong-name': receipt}, {'amplifier-module-provider-example': {**receipt, 'revision': 'b' * 40}}):
        with pytest.raises(ValueError, match='no materialized exact wheel'):
            binding_inputs(collection, bad, [], [], {(URL, SHA): tmp_path})


@pytest.mark.parametrize('change', ['catalog', 'revision', 'package', 'subdirectory', 'missing'])
def test_catalog_alias_binding_cannot_outlive_its_source_or_wheel(tmp_path, change):
    alias = {'module': 'provider-example', 'uri': URI, 'package': 'amplifier-module-provider-example',
             'revision': SHA, 'repository': URL, 'subdirectory': ''}
    collection = {'profiles': ['work'], 'provider_catalog': {'provider-example': URI},
                  'provider_aliases': [alias], 'authored_sources': [{'uri': URI, 'revision': SHA}]}
    receipt = {'path': 'wheel.whl', 'sha256': 'f' * 64, 'revision': SHA, 'repository': URL,
               'subdirectory': '', 'checkout': str(tmp_path)}
    receipts = {'amplifier-module-provider-example': receipt}
    bindings, _sources = binding_inputs(collection, receipts, [], [], {(URL, SHA): tmp_path})
    assert bindings[URI]['resolved_commit'] == SHA
    if change == 'catalog':
        collection['provider_catalog']['provider-example'] = URI.replace('@main', '@other')
    elif change == 'missing':
        receipts.clear()
    else:
        alias[change] = 'b' * 40 if change == 'revision' else 'other'
    with pytest.raises(ValueError, match='alias differs'):
        binding_inputs(collection, receipts, [], [], {(URL, SHA): tmp_path})


@pytest.mark.asyncio
@pytest.mark.parametrize('problem', [None, 'provider', 'behavior', 'profile'])
async def test_collect_prepares_every_profile_and_refuses_silent_configuration_omissions(tmp_path, monkeypatch, problem):
    import amplifier_web
    import collect_consumer_inputs as module
    import package_consumer_host as packaging
    from amplifier_web import app_release_artifacts, runtime_policy_reconciliation
    from amplifier_web.host import config as host_config, session
    from amplifier_foundation.modules import batch as batch_module
    config = feature_configuration()
    installed = tmp_path / 'installed'; installed.mkdir()
    (installed / 'runtime_deps').mkdir()
    (installed / 'runtime_deps/pyproject.toml').write_text('[project]\ndependencies=[]\n')
    (installed / 'provider_sources.json').write_text(json.dumps({'provider-example': URI}))
    (installed / 'release-source.json').write_text('{}')
    source = tmp_path / 'source'; source.mkdir()
    (source / 'pyproject.toml').write_text('[project]\nname="amplifier-module-provider-example"\nversion="1.0"\n')
    wheel = tmp_path / 'application.whl'; wheel.write_bytes(b'exact test wheel')
    monkeypatch.setattr(amplifier_web, '__file__', str(installed / '__init__.py'))
    monkeypatch.setattr(packaging, 'read_wheel', lambda _: None)
    monkeypatch.setattr(packaging, 'application_source', lambda *_: {'revision': SHA})
    monkeypatch.setattr(packaging, 'native_target', lambda: 'test-native')
    monkeypatch.setattr(app_release_artifacts, 'validate_stamp', lambda *_: {'revision': SHA})
    monkeypatch.setattr(module.importlib.metadata, 'version', lambda _: '1.0')
    def absent(name):
        raise module.importlib.metadata.PackageNotFoundError(name)
    monkeypatch.setattr(module.importlib.metadata, 'distribution', absent)
    monkeypatch.setattr(batch_module, 'DependencyBatch', lambda: SimpleNamespace(names={}, installed=False, install_count=0))
    records, calls = {}, []
    @contextmanager
    def observing(_overrides, observed, **_kwargs):
        records['observed'] = observed
        yield
    monkeypatch.setattr(module, 'observe_sources', observing)
    monkeypatch.setattr(host_config, 'load_config', lambda *_a, **_kw: SimpleNamespace(registry_home=tmp_path))
    async def report(*_args, **_kwargs):
        return {'collected': True}
    monkeypatch.setattr(runtime_policy_reconciliation.Collector, 'report', report)
    async def prepare(_workspace, *, bundle, dependency_batch, profile_catalog, **kwargs):
        assert kwargs['global_only'] is True
        calls.append(bundle)
        profile_catalog[bundle] = {'complete': problem != 'profile', 'supportedLoop': True}
        if problem != 'provider':
            dependency_batch.names['amplifier-module-provider-example'] = source
            records['observed'][URI] = {'uri': URI, 'revision': SHA, 'checkout': str(source)}
        if problem != 'behavior':
            uri = config['behaviors'][0]
            records['observed'][uri] = {'uri': uri, 'revision': SHA, 'checkout': str(source)}
    monkeypatch.setattr(session, 'prepare_dependencies', prepare)
    kwargs = dict(app_wheel=wheel, source=SHA, target='test-native', output=tmp_path / 'collection', configuration=config)
    if problem:
        with pytest.raises(ValueError, match=problem):
            await module._collect(**kwargs)
        assert not (tmp_path / 'collection/collection.json').exists()
        return
    result = await module._collect(**kwargs)
    assert calls == config['profiles']
    assert result['configuration'] == config and result['profiles'] == config['profiles']
    assert set(result['profile_catalog']) == set(config['profiles'])
    assert result['packages'][0]['name'] == 'amplifier-module-provider-example'
    assert json.loads((tmp_path / 'collection/shared/settings.yaml').read_text())['bundle']['app'] == config['behaviors']
    seed = tmp_path / 'uv.lock'
    seed.write_text('[[package]]\nname="amplifier-module-provider-example"\nversion="1.0"\nsource={git="' + URL + '?rev=main#' + SHA + '"}\n')
    proof = prepare_project(collection=tmp_path / 'collection/collection.json', seed_lock=seed,
                            output=tmp_path / 'project', bootstrap=['pip==26.3'])
    assert proof['configuration'] == config


@pytest.mark.asyncio
async def test_collection_keeps_owner_context_through_async_preparation_and_restores_on_failure(monkeypatch):
    import collect_consumer_inputs as module
    events = []
    @contextmanager
    def owner():
        events.append('enter')
        try:
            yield
        finally:
            events.append('restore')
    async def prepare(**kwargs):
        assert events == ['enter']
        raise RuntimeError('preparation failed')
    monkeypatch.setattr(module, 'collection_owner', owner)
    monkeypatch.setattr(module, '_collect', prepare)
    with pytest.raises(RuntimeError, match='preparation failed'):
        await module.collect()
    assert events == ['enter', 'restore']


def test_uv_lock_git_identity_requires_commit_and_unambiguous_safe_path():
    assert git_spec(URL + '?rev=main&subdirectory=modules%2Ftool#' + SHA) == {
        'url': URL, 'ref': 'main', 'revision': SHA, 'subdirectory': 'modules/tool'}
    for value in (URL + '?rev=main', URL + '?rev=main&branch=other#' + SHA,
                  URL + '?subdirectory=..%2Fbad#' + SHA, 'https://token@github.com/a/b#' + SHA):
        with pytest.raises(ValueError):
            git_spec(value)


def test_overrides_preserve_authored_commit_and_allow_exact_unversioned_selector():
    assert validate_overrides([{'uri': 'git+' + URL, 'revision': SHA, 'reason': 'Reviewed candidate'}])
    with pytest.raises(ValueError, match='immutable'):
        validate_overrides([{'uri': 'git+' + URL + '@' + 'b' * 40, 'revision': SHA, 'reason': 'candidate'}])
    with pytest.raises(ValueError, match='reason'):
        validate_overrides([{'uri': URI, 'revision': SHA, 'reason': ''}])


def test_freeze_keeps_authored_aliases_and_rejects_inconsistent_revision():
    rows = [{'uri': URI + '#subdirectory=one', 'revision': SHA},
            {'uri': URI + '#subdirectory=two', 'revision': SHA},
            {'uri': 'git+' + URL, 'revision': SHA}]
    frozen = freeze_sources({'authored_sources': rows})
    assert {row['uri'] for row in frozen} == {URI, 'git+' + URL}
    assert {row['revision'] for row in frozen} == {SHA}
    rows[1]['revision'] = 'b' * 40
    with pytest.raises(ValueError, match='resolved differently'):
        freeze_sources({'authored_sources': rows})


@pytest.mark.asyncio
async def test_frozen_collection_refuses_new_moving_source_before_resolution(monkeypatch):
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    async def unexpected(self, uri):
        pytest.fail('Frozen native build must not resolve an unknown source')
    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', unexpected)
    with observe_sources({}, {}, frozen=True), pytest.raises(ValueError, match='outside the frozen selection'):
        await resolver.SimpleSourceResolver.resolve(None, URI)
    assert resolver.SimpleSourceResolver.resolve is unexpected


@pytest.mark.asyncio
async def test_collection_observes_exact_authored_selector_and_restores_resolver(tmp_path, monkeypatch):
    from amplifier_foundation.modules import activator
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    original_declares = activator.bundle_root_declares_module
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    calls = []
    async def ordinary(self, uri):
        calls.append(uri)
        return SimpleNamespace(source_root=tmp_path)
    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', ordinary)
    records = {}
    authored = 'git+' + URL  # No inferred @main alias may be produced.
    override = validate_overrides([{'uri': authored, 'revision': SHA, 'reason': 'candidate'}])
    with observe_sources(override, records):
        await resolver.SimpleSourceResolver.resolve(None, authored + '#subdirectory=behaviors')
    assert calls == ['git+' + URL + '@' + SHA + '#subdirectory=behaviors']
    assert list(records) == [authored + '#subdirectory=behaviors']
    assert records[authored + '#subdirectory=behaviors']['revision'] == SHA
    assert resolver.SimpleSourceResolver.resolve is ordinary
    assert activator.bundle_root_declares_module is original_declares
    (tmp_path / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': 'b' * 40, 'git_url': URL}))
    with observe_sources(override, {}), pytest.raises(ValueError, match='explicitly selected commit'):
        await resolver.SimpleSourceResolver.resolve(None, authored)
    assert resolver.SimpleSourceResolver.resolve is ordinary
    assert activator.bundle_root_declares_module is original_declares


@pytest.mark.asyncio
@pytest.mark.parametrize('declares_module', [False, True])
@pytest.mark.parametrize('entry', ['root', 'behavior'])
async def test_frozen_collection_keeps_required_bundle_root_package(tmp_path, monkeypatch, declares_module, entry):
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.modules.batch import DependencyBatch
    from amplifier_foundation.paths.resolution import ResolvedSource, parse_uri
    from amplifier_foundation.sources.git import GitSourceHandler

    # Match collection's isolated environment: only the exact selected checkout
    # exists, with no moving-ref cache or shared-source binding to mask a mismatch.
    monkeypatch.delenv('AMPLIFIER_SOURCE_STORE', raising=False)
    monkeypatch.setattr(sys, 'path', list(sys.path))
    home = tmp_path / 'registry'
    cache = home / 'cache'
    selected = 'git+' + URL + '@' + SHA
    root = GitSourceHandler()._get_cache_path(parse_uri(selected), cache)
    root.mkdir(parents=True)
    assert root != GitSourceHandler()._get_cache_path(parse_uri(URI), cache)
    (root / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    (root / 'pyproject.toml').write_text(
        '[project]\nname="example-runner"\nversion="1.0"\ndependencies=[]\n')
    helper = root / 'src/example_runner'
    helper.mkdir(parents=True)
    (helper / '__init__.py').write_text('def run():\n    return "root helper"\n')
    module = root / 'modules/tool'
    module.mkdir(parents=True)
    (module / 'pyproject.toml').write_text(
        '[project]\nname="example-tool"\nversion="1.0"\ndependencies=[]\n')
    # Like Recipes, this module needs a helper supplied by bundle-root
    # activation, although its own package has no hard dependency on the root.
    (module / '__init__.py').write_text('from example_runner import run\n')
    authored = URI + '#subdirectory=modules/tool'
    tools = (
        'tools:\n  - module: tool-example\n    source: ' + authored + '\n'
        if declares_module else '')
    (root / 'bundle.md').write_text(
        '---\nbundle:\n  name: example\n' + tools + '---\nBundled instructions.\n')
    entry_uri = URI
    if entry == 'behavior':
        behavior = root / 'behaviors/example.yaml'
        behavior.parent.mkdir()
        behavior.write_text('bundle:\n  name: example-behavior\n' + tools)
        entry_uri += '#subdirectory=behaviors/example.yaml'
    resolved = []

    async def selected_checkout(self, parsed, cache_dir):
        # Only acquisition is replaced; the real resolver, frozen observer,
        # root-package predicate, activation and dependency batch all execute.
        assert parsed.ref == SHA
        assert self._build_git_url(parsed) == URL
        assert Path(cache_dir) == cache
        active = root / parsed.subpath if parsed.subpath else root
        assert active.exists()
        resolved.append(active)
        return ResolvedSource(active_path=active, source_root=root)

    def forbidden(*args, **kwargs):
        pytest.fail('Collect-only regression attempted network or installation')

    monkeypatch.setattr(GitSourceHandler, 'resolve', selected_checkout)
    monkeypatch.setattr(subprocess, 'run', forbidden)
    monkeypatch.setattr(subprocess, 'check_output', forbidden)
    monkeypatch.setattr(DependencyBatch, 'install', forbidden)
    records, batch = {}, DependencyBatch()
    overrides = validate_overrides([{'uri': URI, 'revision': SHA, 'reason': 'Frozen build input'}])
    with observe_sources(overrides, records, frozen=True):
        loaded = await BundleRegistry(home=home, strict=True, persist=False, read_persisted=False).load(entry_uri)
        if entry == 'behavior':
            assert loaded.name == 'example-behavior'
            assert loaded.source_base_paths['example'] == root
        prepared = await loaded.prepare(strict=True, refresh_dependencies=True,
                                        dependency_batch=batch, cache_dir=cache)
    assert not batch.installed and batch.install_count == 0
    assert records[entry_uri] == {'uri': entry_uri, 'revision': SHA, 'checkout': str(root)}
    if declares_module:
        assert records[authored] == {'uri': authored, 'revision': SHA, 'checkout': str(root)}
        assert prepared.resolver.get_module_source('tool-example') == str(module)
        assert module in resolved
        assert batch.names == {'example-runner': root, 'example-tool': module}
    else:
        assert batch.names == {}  # A content-only application's root stays out.


@pytest.mark.asyncio
async def test_collection_preserves_real_package_admission_and_cached_refusal(tmp_path, monkeypatch):
    from amplifier_foundation.modules.activator import ModuleActivator
    from amplifier_foundation.paths.resolution import ResolvedSource
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_foundation.sources.resolver import SimpleSourceResolver

    root = tmp_path / 'source'; root.mkdir()
    module = root / 'modules/example'; module.mkdir(parents=True)
    (root / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    authored = URI + '#subdirectory=modules/example'
    selected = 'git+' + URL + '@' + SHA + '#subdirectory=modules/example'
    overrides = validate_overrides([{'uri': URI, 'revision': SHA, 'reason': 'Exact build input'}])
    records, calls = {}, []
    package_allowed = False

    def admit(uri, *, base_path, purpose):
        calls.append((uri, base_path, purpose))
        if purpose == 'package' and not package_allowed:
            raise SourceResolutionDenied('No selected package wheel')
        return ResolvedSource(active_path=module, source_root=root)

    # Real activation adds its admitted path; keep that test-only change local.
    monkeypatch.setattr(sys, 'path', list(sys.path))
    resolver = SimpleSourceResolver(cache_dir=tmp_path / 'cache', base_path=tmp_path)
    activator = ModuleActivator(cache_dir=tmp_path / 'cache', base_path=tmp_path, install_deps=False)
    original = SimpleSourceResolver.resolve
    with source_resolution_policy(admit), observe_sources(overrides, records, frozen=True):
        assert (await resolver.resolve(authored)).active_path == module
        with pytest.raises(SourceResolutionDenied, match='No selected package wheel'):
            await activator.activate('tool-example', authored)
        assert str(module) not in sys.path
        package_allowed = True
        assert await activator.activate('tool-example', authored) == module
        package_allowed = False
        with pytest.raises(SourceResolutionDenied, match='No selected package wheel'):
            await activator.activate('tool-example', authored)  # Cached activation still admits.
        with pytest.raises(ValueError, match='Unknown source admission purpose'):
            await resolver.resolve(authored, purpose='unclassified')
    assert SimpleSourceResolver.resolve is original
    assert calls == [(selected, tmp_path, purpose) for purpose in ('source', 'package', 'package', 'package')]
    assert records == {authored: {'uri': authored, 'revision': SHA, 'checkout': str(root)}}


def wheel_row(name='demo', tag='py3-none-any', digest='1' * 64):
    filename = f'{name}-1.0-{tag}.whl'
    return {'name': name, 'version': '1.0', 'source': {'registry': 'https://pypi.org/simple'},
            'wheels': [{'url': 'https://files.pythonhosted.org/packages/' + filename, 'hash': 'sha256:' + digest}]}


def test_native_wheel_never_falls_back_to_sdist_or_other_architecture():
    package = wheel_row(tag='cp313-cp313-win_arm64')
    package['sdist'] = {'url': 'https://example.org/demo.tar.gz'}
    with pytest.raises(ValueError, match='No native prebuilt'):
        native_wheel(package, [Tag('cp313', 'cp313', 'manylinux_2_28_x86_64')])
    assert native_wheel(wheel_row(), [Tag('py3', 'none', 'any')])[0] == 'demo-1.0-py3-none-any.whl'


def test_cached_wheel_hash_is_verified_before_copy(tmp_path):
    cache, output = tmp_path / 'cache', tmp_path / 'output'
    cache.mkdir(); output.mkdir()
    (cache / 'demo-1.0-py3-none-any.whl').write_bytes(b'changed')
    with pytest.raises(ValueError, match='Cached wheel differs'):
        download_wheel(wheel_row(), output, cache)
    assert not list(output.iterdir())


def sdist_bytes(*, link=False):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as archive:
        item = tarfile.TarInfo('demo-1.0/README')
        if link:
            item.type = tarfile.SYMTYPE; item.linkname = '/elsewhere'
            archive.addfile(item)
        else:
            data = b'exact selected source'; item.size = len(data)
            archive.addfile(item, io.BytesIO(data))
    return stream.getvalue()


def test_missing_native_wheel_is_built_from_hash_bound_source_only(tmp_path, monkeypatch):
    import hashlib
    import materialize_consumer_inputs as module
    output = tmp_path / 'wheels'; output.mkdir()
    data = sdist_bytes()
    package = {'name': 'demo', 'version': '1.0', 'wheels': [],
               'sdist': {'url': 'https://example.org/demo.tar.gz', 'hash': 'sha256:' + hashlib.sha256(data).hexdigest()}}
    monkeypatch.setattr(module, 'urlopen', lambda *a, **k: io.BytesIO(data))
    def build(command, **kwargs):
        source = Path(command[-1])
        assert (source / 'README').read_bytes() == b'exact selected source'
        assert '--no-sources' in command
        dest = Path(command[command.index('--out-dir') + 1]); dest.mkdir()
        with zipfile.ZipFile(dest / 'demo-1.0-py3-none-any.whl', 'w') as wheel:
            wheel.writestr('demo-1.0.dist-info/METADATA', 'Metadata-Version: 2.1\nName: demo\nVersion: 1.0\n')
            wheel.writestr('demo-1.0.dist-info/WHEEL', 'Wheel-Version: 1.0\nTag: py3-none-any\n')
    monkeypatch.setattr(module.subprocess, 'run', build)
    receipt = module.registry_input(package, output, 'uv')
    assert receipt['acquisition']['sha256'] == hashlib.sha256(data).hexdigest()
    assert receipt['sha256'] == sha256(receipt['path'])
    package['name'] = 'amplifier-core'
    with pytest.raises(ValueError, match='published native wheel'):
        module.registry_input(package, output, 'uv')


def test_mac_crypto_source_build_binds_native_static_libraries(tmp_path, monkeypatch):
    import materialize_consumer_inputs as module
    prefix = tmp_path / 'openssl'; (prefix / 'lib').mkdir(parents=True)
    for name in ('libssl.a', 'libcrypto.a'):
        (prefix / 'lib' / name).write_bytes(name.encode())
    monkeypatch.setattr(module.sys, 'platform', 'darwin')
    monkeypatch.setattr(module, 'native_target', lambda: 'darwin-x86_64')
    monkeypatch.setattr(module.shutil, 'which', lambda name: '/build/bin/brew')
    monkeypatch.setattr(module.subprocess, 'check_output', lambda *a, **k: str(prefix))
    calls = []
    monkeypatch.setattr(module.subprocess, 'run', lambda command, **kwargs: calls.append(command))
    environment, receipt = module.native_source_environment({'name': 'cryptography'})
    assert environment['OPENSSL_STATIC'] == '1'
    assert environment['OPENSSL_DIR'] == str(prefix)
    assert receipt['target'] == 'darwin-x86_64'
    assert len(receipt['libraries']) == len(calls) == 2
    assert all(command[2:] == ['-verify_arch', 'x86_64'] and Path(command[1]).is_file() for command in calls)
    assert {row['sha256'] for row in receipt['libraries']} == {
        sha256(prefix / 'lib/libssl.a'), sha256(prefix / 'lib/libcrypto.a')}
    (prefix / 'lib/libssl.a').unlink()
    with pytest.raises(ValueError, match='no static OpenSSL'):
        module.native_source_environment({'name': 'cryptography'})
    assert module.native_source_environment({'name': 'other'})[1] is None


@pytest.mark.parametrize('changed', ['hash', 'link', 'url'])
def test_native_source_build_rejects_unverified_archive_before_execution(tmp_path, monkeypatch, changed):
    import hashlib
    import materialize_consumer_inputs as module
    output = tmp_path / 'wheels'; output.mkdir()
    data = sdist_bytes(link=changed == 'link')
    package = {'name': 'demo', 'version': '1.0', 'sdist': {
        'url': 'https://token@example.org/demo.tar.gz' if changed == 'url' else 'https://example.org/demo.tar.gz',
        'hash': 'sha256:' + ('0' * 64 if changed == 'hash' else hashlib.sha256(data).hexdigest())}}
    monkeypatch.setattr(module, 'urlopen', lambda *a, **k: io.BytesIO(data))
    monkeypatch.setattr(module.subprocess, 'run', lambda *a, **k: pytest.fail('Unverified input was executed'))
    with pytest.raises(ValueError):
        module.build_locked_sdist(package, output, 'uv')
    assert not list(output.iterdir())


def test_git_environment_selection_checks_commit_and_origin():
    package = {'name': 'demo', 'version': '1.0', 'source': {'git': URL + '?rev=main#' + SHA}}
    installed = [{'name': 'demo', 'version': '1.0', 'direct_url': {'url': URL, 'vcs_info': {'commit_id': SHA}}}]
    assert select_packages({'package': [package]}, installed, app_wheel=None) == [package]
    installed[0]['direct_url']['vcs_info']['commit_id'] = 'b' * 40
    with pytest.raises(ValueError, match='provenance'):
        select_packages({'package': [package]}, installed, app_wheel=None)


def test_runtime_aliases_only_from_authored_sources_and_requirements(tmp_path):
    receipt = {'path': 'wheel.whl', 'sha256': 'f' * 64, 'revision': SHA,
               'repository': URL, 'subdirectory': 'modules/tool', 'checkout': str(tmp_path)}
    no_ref = 'git+' + URL
    collection = {'profiles': ['work'], 'authored_sources': [{'uri': no_ref + '#subdirectory=behaviors', 'revision': SHA}]}
    bindings, runtime = binding_inputs(collection, {'demo': receipt}, [], [], {(URL, SHA): tmp_path})
    assert {r['uri'] for r in runtime['sources']} == {no_ref, 'git+' + URL + '@' + SHA}
    assert URI not in {r['uri'] for r in runtime['sources']}
    assert bindings[no_ref + '#subdirectory=modules/tool']['wheel_sha256'] == 'f' * 64
    with pytest.raises(ValueError, match='different packages'):
        binding_inputs(collection, {'demo': receipt}, [], [Requirement('demo @ git+' + URL + '@main#subdirectory=other')], {(URL, SHA): tmp_path})
    with pytest.raises(ValueError, match='immutable'):
        binding_inputs(collection, {'demo': receipt}, [], [Requirement('demo @ git+' + URL + '@' + 'b' * 40 + '#subdirectory=modules/tool')], {(URL, SHA): tmp_path})


def test_project_keeps_profile_selection_over_seed_lock(tmp_path):
    wheel = tmp_path / 'app.whl'; wheel.write_bytes(b'stamped app placeholder')
    collection = tmp_path / 'collection.json'
    collection.write_text(json.dumps({'schema_version': 1, 'app': {'wheel': str(wheel), 'wheel_sha256': sha256(wheel)},
        'packages': [{'name': 'demo', 'uri': URI, 'revision': SHA, 'subdirectory': ''}],
        'runtime_roots': ['demo'], 'runtime_sources': {'demo': {'git': URL, 'rev': 'main'}}}))
    seed = tmp_path / 'uv.lock'
    seed.write_text('[[package]]\nname="demo"\nversion="1.0"\nsource={git="' + URL + '?rev=main#' + 'b' * 40 + '"}\n')
    out = tmp_path / 'project'
    receipt = prepare_project(collection=collection, seed_lock=seed, output=out, bootstrap=['pip==26.3'])
    assert receipt['git_selections']['demo']['revision'] == SHA
    assert SHA in (out / 'pyproject.toml').read_text()
    assert (out / 'uv.lock').read_bytes() == seed.read_bytes()
    # A failed provenance check occurs before uv is located or executed.
    collection.write_text('{}')
    with pytest.raises(ValueError, match='collection or build project changed'):
        materialize(project=out, output=tmp_path / 'materialized', uv='does-not-exist')


def test_exact_checkout_reuses_committed_seed_without_copying_dirty_files(tmp_path):
    seed = tmp_path / 'seed'; seed.mkdir()
    subprocess.run(['git', 'init', '-q', str(seed)], check=True)
    subprocess.run(['git', '-C', str(seed), 'config', 'user.email', 'test@example.invalid'], check=True)
    subprocess.run(['git', '-C', str(seed), 'config', 'user.name', 'Test'], check=True)
    (seed / 'tracked').write_text('exact bytes')
    subprocess.run(['git', '-C', str(seed), 'add', 'tracked'], check=True)
    subprocess.run(['git', '-C', str(seed), 'commit', '-qm', 'fixture'], check=True)
    subprocess.run(['git', '-C', str(seed), 'remote', 'add', 'origin', URL], check=True)
    revision = subprocess.check_output(['git', '-C', str(seed), 'rev-parse', 'HEAD'], text=True).strip()
    (seed / 'tracked').write_text('uncommitted change')
    (seed / 'private').write_text('untracked')
    checkout = acquire_checkout(URL, revision, tmp_path / 'owned', seed=seed)
    assert (checkout / 'tracked').read_text() == 'exact bytes'
    assert not (checkout / 'private').exists()


def test_unselected_optional_direct_dependency_needs_no_binding():
    collection = {'profiles': ['work'], 'authored_sources': []}
    wheel = SimpleNamespace(requirements=[Requirement('optional @ git+' + URL + '@main ; extra == "optional"')])
    bindings, sources = binding_inputs(collection, {}, [wheel], [], {})
    assert not bindings and not sources['sources']
    with pytest.raises(ValueError, match='no exact Git wheel'):
        binding_inputs(collection, {}, [], [Requirement('optional @ git+' + URL + '@main')], {})


def test_windows_collection_uses_private_native_owner_under_user_temp_and_retains_sources(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    user_temp, output = tmp_path / 'user-temp', tmp_path / 'runner-work'
    user_temp.mkdir(); output.mkdir()
    calls = []
    @contextmanager
    def private(path, *, owned_root, create):
        calls.append((path, owned_root, create))
        assert path == owned_root or path.parent == owned_root
        assert owned_root.parent == user_temp
        assert create and not path.exists()
        path.mkdir()
        yield
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(user_temp))
    monkeypatch.setattr(windows_files, 'directory', private)
    state, shared, workspace = module.collection_state(output)
    root = state.parent
    assert [row[0] for row in calls] == [root, state, shared, workspace]
    assert all(row[1] == root for row in calls)
    assert not (output / 'shared').exists()
    receipt = json.loads((output / 'private-state.json').read_text())
    assert receipt['root'] == str(root) and receipt['owner'] == 'consumer-build-collection'
    # The returned source cache remains alive for the following materializer.
    (shared / 'source-checkout').mkdir()
    assert (shared / 'source-checkout').exists()


def test_windows_collection_refuses_linked_temp_before_private_creation(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    actual, alias, output = tmp_path / 'actual', tmp_path / 'alias', tmp_path / 'output'
    actual.mkdir(); output.mkdir(); alias.symlink_to(actual, target_is_directory=True)
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(alias))
    monkeypatch.setattr(windows_files, 'directory', lambda *a, **k: pytest.fail('Linked TEMP must be rejected before creation'))
    with pytest.raises(ValueError, match='reparse'):
        module.collection_state(output)
    assert not list(actual.iterdir())


def test_windows_collection_does_not_fallback_or_repair_if_private_owner_refuses(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    from amplifier_web import windows_files
    user_temp, output = tmp_path / 'user-temp', tmp_path / 'output'
    user_temp.mkdir(); output.mkdir()
    @contextmanager
    def refused(*args, **kwargs):
        raise PermissionError('Untrusted ancestor')
        yield
    monkeypatch.setattr(module.sys, 'platform', 'win32')
    monkeypatch.setenv('TEMP', str(user_temp))
    monkeypatch.setattr(windows_files, 'directory', refused)
    with pytest.raises(PermissionError, match='Untrusted ancestor'):
        module.collection_state(output)
    assert not list(output.iterdir()) and not list(user_temp.iterdir())


def test_posix_collection_keeps_existing_output_layout(tmp_path, monkeypatch):
    import collect_consumer_inputs as module
    monkeypatch.setattr(module.sys, 'platform', 'linux')
    assert module.collection_state(tmp_path) == tuple(tmp_path / name for name in ('state', 'shared', 'workspace'))
    assert not (tmp_path / 'private-state.json').exists()


@pytest.mark.asyncio
async def test_unversioned_main_alias_binds_only_verified_matching_commit(tmp_path, monkeypatch):
    resolver = pytest.importorskip('amplifier_foundation.sources.resolver')
    unversioned = 'git+' + URL
    main_uri = 'git+' + URL + '@main'
    checkout_same = tmp_path / 'same'
    checkout_same.mkdir()
    (checkout_same / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': SHA, 'git_url': URL}))
    checkout_other = tmp_path / 'other'
    checkout_other.mkdir()
    (checkout_other / '.amplifier_cache_meta.json').write_text(json.dumps({'commit': 'b' * 40, 'git_url': URL}))

    calls = []
    mode = {'target': checkout_same, 'fail': False}

    async def resolve(self, uri):
        calls.append(uri)
        if mode['fail']:
            raise RuntimeError('Branch main does not exist')
        return SimpleNamespace(source_root=mode['target'])

    monkeypatch.setattr(resolver.SimpleSourceResolver, 'resolve', resolve)
    cfg = SimpleNamespace(registry_home=tmp_path)

    # 1. Matching @main commit is verified and bound alongside the unversioned selector.
    observed = {unversioned: {'uri': unversioned, 'revision': SHA, 'checkout': str(checkout_same)}}
    with observe_sources({}, observed):
        aliases = await collect_unversioned_main_aliases(cfg, observed, {}, frozen=False)
    assert calls == [main_uri]
    assert aliases == [{'source': unversioned, 'uri': main_uri, 'revision': SHA}]
    assert observed[main_uri]['revision'] == SHA
    receipts = {'amplifier-module-hooks-approval': {
        'sha256': 'f' * 64, 'revision': SHA, 'repository': URL, 'subdirectory': ''}}
    collection = {'profiles': ['work'], 'authored_sources': list(observed.values())}
    bindings, sources = binding_inputs(collection, receipts, [], [], {(URL, SHA): checkout_same})
    assert bindings[unversioned] == bindings[main_uri] == {'wheel_sha256': 'f' * 64, 'resolved_commit': SHA}
    assert {row['uri'] for row in sources['sources']} >= {unversioned, main_uri}

    # 2. Divergent @main commit is never bound.
    calls.clear()
    mode['target'] = checkout_other
    divergent = {unversioned: {'uri': unversioned, 'revision': SHA, 'checkout': str(checkout_same)}}
    with observe_sources({}, divergent):
        aliases = await collect_unversioned_main_aliases(cfg, divergent, {}, frozen=False)
    assert aliases == []
    assert main_uri not in divergent

    # 3. Missing @main branch is skipped cleanly without error.
    calls.clear()
    mode['fail'] = True
    missing_main = {unversioned: {'uri': unversioned, 'revision': SHA, 'checkout': str(checkout_same)}}
    with observe_sources({}, missing_main):
        aliases = await collect_unversioned_main_aliases(cfg, missing_main, {}, frozen=False)
    assert aliases == []
    assert main_uri not in missing_main

    # 4. Frozen collection respects override boundary: skips absent @main, binds frozen @main.
    calls.clear()
    mode.update(target=checkout_same, fail=False)
    frozen_only_unversioned = validate_overrides([{'uri': unversioned, 'revision': SHA, 'reason': 'Frozen'}])
    frozen_obs = {unversioned: {'uri': unversioned, 'revision': SHA, 'checkout': str(checkout_same)}}
    with observe_sources(frozen_only_unversioned, frozen_obs, frozen=True):
        aliases = await collect_unversioned_main_aliases(cfg, frozen_obs, frozen_only_unversioned, frozen=True)
    assert calls == [] and aliases == [] and main_uri not in frozen_obs

    frozen_both = validate_overrides([
        {'uri': unversioned, 'revision': SHA, 'reason': 'Frozen'},
        {'uri': main_uri, 'revision': SHA, 'reason': 'Frozen verified main alias'},
    ])
    frozen_obs2 = {unversioned: {'uri': unversioned, 'revision': SHA, 'checkout': str(checkout_same)}}
    with observe_sources(frozen_both, frozen_obs2, frozen=True):
        aliases = await collect_unversioned_main_aliases(cfg, frozen_obs2, frozen_both, frozen=True)
    assert calls == ['git+' + URL + '@' + SHA]
    assert aliases == [{'source': unversioned, 'uri': main_uri, 'revision': SHA}]
    assert frozen_obs2[main_uri]['revision'] == SHA
