from pathlib import Path
from types import SimpleNamespace
import copy
import json

import pytest

from amplifier_web.consumer_runtime import PackagedRuntime
from amplifier_web.runtime import RuntimeManager, RuntimeStartupError
from test_consumer_runtime import no_source_preparation
from test_host_session_resume import mounted_host


@pytest.fixture
def selection(tmp_path, monkeypatch):
    manager = RuntimeManager()
    manager.home = tmp_path
    payload = tmp_path / 'payload'
    payload.mkdir()
    # The loader is mocked below; the cache still witnesses the manifest file.
    (payload / 'bundle.json').write_text('{}', encoding='utf-8')
    runtime = PackagedRuntime(folder=payload, sha256='a' * 64, sources=(), local_roots=(),
        manifest={'python': 'python/bin/python3.13', 'runtime': {'profiles': ['work']}})
    calls = []
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', str(tmp_path / 'payload'))
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'a' * 64)
    def load(bundle, *, expected_sha256):
        calls.append((bundle, expected_sha256))
        return runtime
    monkeypatch.setattr('amplifier_web.consumer_runtime.load_runtime', load)
    config = SimpleNamespace(active_bundle='work', registrations={'work': 'git+https://example.invalid/work@main'},
                             workspace=tmp_path, home=tmp_path, config_home=tmp_path, settings={})
    monkeypatch.setattr('amplifier_web.host.config.read_config', lambda *a, **kw: config)
    return manager, runtime, calls, config


def test_standard_packaged_worker_uses_private_python_without_uv(selection, monkeypatch):
    manager, selected, calls, config = selection
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv', lambda: pytest.fail('must not resolve packages'))
    command = manager._command(None, home=manager.home)
    assert command[:3] == [str(selected.python), '-B', '-s']
    assert Path(command[3]).name == 'runtime_worker.py'
    assert '--project' not in command
    assert manager._command(None, home=manager.home) == command
    assert len(calls) == 1  # no whole-payload scan on each chat


def test_changed_selection_is_validated_again(selection, monkeypatch):
    manager, selected, calls, _ = selection
    manager._command(None, home=manager.home)
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'b' * 64)
    manager._command(None, home=manager.home)
    assert [row[1] for row in calls] == ['a' * 64, 'b' * 64]


def test_incomplete_selection_does_not_fall_back_to_network_installs(selection, monkeypatch):
    manager, _, _, _ = selection
    monkeypatch.delenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256')
    with pytest.raises(RuntimeStartupError, match='selection is incomplete'):
        manager._command(None, home=manager.home)


def test_invalid_payload_does_not_fall_back_to_uv(selection, monkeypatch):
    manager, _, _, _ = selection
    monkeypatch.setattr('amplifier_web.consumer_runtime.load_runtime',
                        lambda *a, **k: (_ for _ in ()).throw(ValueError('payload changed')))
    monkeypatch.setattr('amplifier_web.host_dependencies.require_uv', lambda: pytest.fail('must not resolve packages'))
    with pytest.raises(ValueError, match='payload changed'):
        manager._command(None, home=manager.home)


def test_nonchannel_component_generation_uses_its_own_preparation(selection):
    manager, _, calls, _ = selection
    assert manager._consumer_runtime('b' * 32, home=manager.home) is None
    assert calls == [(manager.home / 'payload', 'a' * 64)]


def test_standard_profile_allows_provider_settings_without_installation(selection):
    manager, selected, _, config = selection
    config.settings = {'config': {'providers': [{'module': 'provider-openai', 'config': {'model': 'example'}}]},
                       'sources': {'modules': {}, 'bundles': {}}}
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is selected


@pytest.mark.parametrize('placement', ['provider', 'unused-override'])
@pytest.mark.parametrize('composed', [False, True])
def test_included_connection_source_does_not_trigger_package_resolution(selection, placement, composed):
    manager, selected, _, config = selection
    uri = 'git+https://example.invalid/provider-openai@main'
    if composed:
        uri = 'git+https://example.invalid/provider-openai@' + 'b'*40
        selected.manifest['composition'] = {'schemaVersion': 1, 'kind': 'amplifier-composed-payload',
                                            'runtimeInputSha256': 'c'*64}
    selected.sources = [{'uri': uri}]
    admitted = []
    selected.admit = lambda reference, **kw: admitted.append((reference, kw.get('purpose', 'source')))
    if placement == 'provider':
        config.settings = {'config': {'providers': [{'module': 'provider-openai', 'source': uri}]}}
    else:
        config.settings = {'sources': {'modules': {'provider-openai': uri}}}
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is selected
    # Composed payloads select their base independently of unused registrations.
    # A used override is admitted by native preparation (covered below).
    expected = [] if composed else [(uri, 'source')]
    assert admitted == expected


@pytest.mark.parametrize('override', ['included', 'different-pin', 'uncaptured-branch'])
async def test_used_module_override_keeps_exact_package_admission(tmp_path, monkeypatch, override):
    import sys
    from amplifier_foundation import BundleRegistry
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.host.config import HostConfig
    from amplifier_web.host.session import module_source
    from test_consumer_runtime import bundle, reseal

    payload, uri = bundle(tmp_path)
    root = payload / ('runtime/sources/' + 'b' * 24)
    (root / 'bundle.md').write_text(
        '---\nbundle:\n  name: packaged-example\n  version: 1.0.0\ntools:\n'
        f'  - module: tool-example\n    source: {uri}\n---\n')
    reseal(payload)
    selected = load_runtime(payload, expected_sha256=manifest_digest(payload))
    chosen = uri if override == 'included' else uri.rsplit('@', 1)[0] + '@' + (
        'd' * 40 if override == 'different-pin' else 'uncaptured-branch')
    config = HostConfig(tmp_path / 'home', tmp_path,
        {'sources': {'modules': {'tool-example': chosen}}}, tmp_path / 'foundation')
    # Exercise actual source selection and policy, with acquisition/installers
    # forbidden rather than supplied a successful substitute.
    def forbidden(*args, **kwargs):
        pytest.fail('A used override attempted acquisition or dependency installation')
    for name, kind in (('file', 'File'), ('git', 'Git'), ('http', 'Http'), ('zip', 'Zip')):
        handler = __import__('amplifier_foundation.sources.' + name, fromlist=['x'])
        monkeypatch.setattr(getattr(handler, kind + 'SourceHandler'), 'resolve', forbidden)
    monkeypatch.setattr('subprocess.run', forbidden)
    monkeypatch.setattr('subprocess.check_output', forbidden)
    path_before = sys.path[:]
    admitted = []
    def admit(reference, **kwargs):
        admitted.append((reference, kwargs.get('purpose', 'source')))
        return selected.admit(reference, **kwargs)
    try:
        with source_resolution_policy(admit):
            loaded = await BundleRegistry(home=tmp_path / 'registry', strict=True,
                                          persist=False, read_persisted=False).load(uri)
            async def prepare():
                return await prepare_bundle(loaded, install_deps=False, strict=True,
                    cache_dir=tmp_path / 'absent-cache',
                    source_resolver=lambda module, source: module_source(config, False, module, source))
            if override == 'included':
                prepared = await prepare()
                assert prepared.resolver.resolve('tool-example', uri).resolve() == root
                assert (chosen, 'package') in admitted
            else:
                with pytest.raises(SourceResolutionDenied):
                    await prepare()
                assert (chosen, 'package') in admitted
                assert sys.path == path_before
        assert config.settings['sources']['modules']['tool-example'] == chosen
        assert not (tmp_path / 'absent-cache').exists()
    finally:
        sys.path[:] = path_before


def test_damaged_included_connection_source_cannot_fall_back_to_network(selection):
    manager, selected, _, config = selection
    uri = 'git+https://example.invalid/provider-openai@main'
    selected.sources = [{'uri': uri}]
    def damaged(*a, **k):
        raise ValueError('selected source bytes changed')
    selected.admit = damaged
    config.settings = {'config': {'providers': [{'module': 'provider-openai', 'source': uri}]}}
    with pytest.raises(ValueError, match='source bytes changed'):
        manager._consumer_runtime(None, home=manager.home,
                                  session={'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'})


@pytest.mark.parametrize('placement', ['root', 'child', 'nested'])
@pytest.mark.parametrize('isolated', [False, True])
async def test_packaged_provider_refusal_reaches_native_isolation_without_installing(
        tmp_path, monkeypatch, no_source_preparation, placement, isolated):
    from amplifier_core.module_sources import ModuleNotFoundError as CoreModuleNotFoundError
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import source_resolution_policy, SourceResolutionDenied
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.provider_isolation import ProviderIsolation, ProviderUnavailable, UnavailableProvider, require_selected
    from test_consumer_runtime import bundle, reseal
    import sys
    monkeypatch.setattr(sys, 'path', sys.path[:])

    payload, included = bundle(tmp_path)
    manifest = json.loads((payload / 'bundle.json').read_text())
    manifest['composition'] = {'schemaVersion': 1, 'kind': 'amplifier-composed-payload',
                               'runtimeInputSha256': 'c' * 64}
    (payload / 'bundle.json').write_text(json.dumps(manifest))
    reseal(payload)
    selected = load_runtime(payload, expected_sha256=manifest_digest(payload))
    unavailable = 'git+https://example.invalid/provider-other@main'
    rows = [{'module': 'provider-example', 'instance_id': 'healthy', 'source': included},
            *[{'module': 'provider-other', 'instance_id': name, 'source': unavailable}
              for name in ('alternate-one', 'alternate-two')]]
    original = copy.deepcopy(rows)
    manager = RuntimeManager()
    config = SimpleNamespace(workspace=tmp_path, home=tmp_path, settings={'config': {'providers': rows}})
    monkeypatch.setattr('amplifier_web.host.config.read_config', lambda *a, **k: config)
    monkeypatch.setattr(manager, '_load_consumer_runtime', lambda *a, **k: selected)
    for key, value in selected.environment().items():
        monkeypatch.setenv(key, value)
    assert manager._consumer_runtime('b' * 32, home=tmp_path,
        session={'id': 'chat', 'workspace': str(tmp_path), 'bundle': 'work'}) is selected

    policy = ProviderIsolation()
    plan = {'providers': rows}
    if placement != 'root':
        plan = {'agents': {'child': plan}}
    if placement == 'nested':
        plan = {'agents': {'outer': plan}}
    loaded = Bundle(name='provider-isolation', base_path=payload / selected.sources[0]['root'], **plan)
    original_plan = copy.deepcopy(loaded.to_mount_plan())
    with source_resolution_policy(selected.admit):
        options = {'provider_failure_policy': policy.preparation_failed} if isolated else {}
        if not isolated:
            with pytest.raises(SourceResolutionDenied):
                await prepare_bundle(loaded, strict=True, install_deps=False,
                                     cache_dir=tmp_path / 'absent-cache')
            assert not (tmp_path / 'absent-cache').exists()
            return
        prepared = await prepare_bundle(loaded, strict=True, install_deps=False,
            cache_dir=tmp_path / 'absent-cache', **options)
        for row in rows[1:]:
            with pytest.raises(CoreModuleNotFoundError) as refused:
                prepared.resolver.resolve(row['module'], source_hint=row['source'])
            assert isinstance(refused.value.__cause__, SourceResolutionDenied)
    assert prepared.mount_plan == original_plan and rows == original
    assert not policy.failure(rows[0])
    assert len(prepared.provider_preparation_failures) == 2
    markers = {row['instance_id']: UnavailableProvider(row, policy.failure(row)) for row in rows[1:]}
    assert all(marker.failure['reason_code'] == 'provider_preparation_failed' for marker in markers.values())
    healthy = object()
    loop = SimpleNamespace(root_provider=healthy)
    loop._select_provider = lambda _: loop.root_provider
    coordinator = SimpleNamespace(get=lambda key: {'providers': {'healthy': healthy, **markers},
                                                   'orchestrator': loop}[key])
    require_selected(coordinator)
    for marker in markers.values():
        loop.root_provider = marker
        with pytest.raises(ProviderUnavailable):
            require_selected(coordinator)
    assert not (tmp_path / 'absent-cache').exists()


@pytest.mark.parametrize('section', ['tools', 'hooks', 'session', 'child', 'nested'])
async def test_package_policy_still_refuses_non_provider_sources(
        tmp_path, no_source_preparation, section):
    from amplifier_foundation import Bundle
    from amplifier_foundation.sources.policy import SourceResolutionDenied, source_resolution_policy
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.host.components import prepare_bundle
    from amplifier_web.provider_isolation import ProviderIsolation
    from test_consumer_runtime import bundle

    payload, _ = bundle(tmp_path)
    selected = load_runtime(payload, expected_sha256=manifest_digest(payload))
    row = {'module': 'provider-other', 'source': 'git+https://example.invalid/uncovered@main'}
    plan = {'session': {'orchestrator': row}} if section == 'session' else {
        section if section in {'tools', 'hooks'} else 'tools': [row]}
    if section in {'child', 'nested'}:
        plan = {'agents': {'child': plan}}
    if section == 'nested':
        plan = {'agents': {'outer': plan}}
    # Sharing the same source with an isolated account cannot admit a tool/hook.
    loaded = Bundle(name='strict-modules', providers=[row], **plan)
    with source_resolution_policy(selected.admit), pytest.raises(SourceResolutionDenied):
        await prepare_bundle(loaded, strict=True, install_deps=False,
            provider_failure_policy=ProviderIsolation().preparation_failed,
            cache_dir=tmp_path / 'absent-cache')
    assert not (tmp_path / 'absent-cache').exists()


@pytest.mark.parametrize('saved', ['malformed', 'not-object', 'large'])
async def test_composed_selection_leaves_saved_plan_validation_to_session_owner(
        mounted_host, monkeypatch, saved):
    h = mounted_host
    folder = h.home / 'sessions' / h.runtime.session_id
    folder.mkdir(parents=True, exist_ok=True)
    plan = {'session': {'orchestrator': {'module': 'loop-live'}, 'context': {'module': 'context-simple'}},
            'providers': [{'module': 'provider-fixture'}], 'instruction': 'x' * (1024 * 1024)}
    text = {'malformed': '{', 'not-object': '[]', 'large': json.dumps(plan)}[saved]
    (folder / 'configuration.json').write_text(text)
    selected = PackagedRuntime(folder=h.home, sha256='a' * 64, sources=(), local_roots=(),
        manifest={'composition': {'schemaVersion': 1, 'kind': 'amplifier-composed-payload',
                                  'runtimeInputSha256': 'b' * 64}})
    manager = RuntimeManager()
    monkeypatch.setattr(manager, '_load_consumer_runtime', lambda *a, **k: selected)
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', str(h.home))
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'a' * 64)
    monkeypatch.setattr('amplifier_web.host.config.read_config',
                        lambda *a, **k: pytest.fail('The selector reread saved configuration'))
    assert manager._consumer_runtime('b' * 32, home=h.home,
        session={'id': h.runtime.session_id, 'workspace': str(h.config.workspace)}) is selected
    # The real session entry owns JSON parsing and mount-plan validation before
    # preparation or input; the selector no longer adds its own byte limit.
    if saved == 'large':
        await h.prepare()
        assert h.loaded.instruction == plan['instruction']
        h.loaded.prepare.assert_awaited_once()
    else:
        with pytest.raises(ValueError):
            await h.prepare()
        h.loaded.prepare.assert_not_awaited()
    h.session.execute.assert_not_called()


@pytest.mark.parametrize('settings', [
    {'sources': {'modules': {'provider-openai': 'git+https://example.invalid/provider@custom'}}},
    {'bundle': {'added': {'custom': 'git+https://user:pass@example.invalid/bundle@main'}}},
    {'bundle': {'added': {'custom': 'http://example.invalid/bundle.yaml'}}},
    {'bundle': {'added': {'custom': 'file://remote.invalid/share/bundle.yaml'}}},
    {'bundle': {'added': {'custom': 'file://[bad'}}},
    {'bundle': {'added': {'custom': 'file://'}}},
    {'bundle': {'added': {'custom': 'file://localhost'}}},
    {'bundle': {'added': {'custom': 'git+https://[bad/repo@main'}}},
    {'bundle': {'added': {'custom': ''}}},
    {'bundle': {'added': {'custom': '   '}}},
    {'bundle': {'added': {'custom': None}}},
    {'bundle': {'added': {'custom': 123}}},
    {'bundle': {'added': None}},
    {'bundle': None},
    {'bundle': 'not-a-dict'},
    {'bundle': []},
    {'bundle': {'app': 'not-a-list'}},
    {'sources': None},
    {'sources': {'bundles': None}},
    {'sources': {'bundles': ['not-a-dict']}},
    {'sources': {'bundles': {'custom': ''}}},
    {'sources': {'bundles': {'custom': None}}},
    {'sources': {'bundles': {'custom': 'file://[bad'}}},
    {'overrides': None},
    {'config': 'not-a-dict'},
    {'config': {'providers': [{'module': 'provider-custom', 'source': 'git+https://example.invalid/custom@main'}]}},
    {'overrides': {'openai': {'source': 'git+https://example.invalid/custom@main'}}},
    {'bundle': {'app': ['/custom/behavior.yaml']}},
])
def test_uncaptured_sources_do_not_select_the_packaged_worker(selection, settings):
    manager, _, _, config = selection
    config.settings = settings
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is None


@pytest.mark.parametrize('settings', [
    {'bundle': {'added': {'custom': 'git+https://example.invalid/bundle@main'}}},
    {'bundle': {'added': {'custom': '/tmp/local-bundle'}}},
    {'bundle': {'added': {'custom': 'file:///tmp/local-bundle'}}},
    {'bundle': {'added': {'custom': 'file://localhost/tmp/local-bundle'}}},
    {'sources': {'bundles': {'custom': 'git+https://example.invalid/bundle@main'}}},
])
def test_custom_bundle_registrations_select_the_packaged_worker(selection, settings):
    manager, selected, _, config = selection
    config.settings = settings
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is selected


@pytest.mark.parametrize('profile', [
    'my-custom-alias',
    'git+https://example.invalid/custom-profile@main',
    '/tmp/direct-local-bundle',
    'file:///tmp/direct-local-bundle',
    'file://localhost/tmp/direct-local-bundle',
])
def test_valid_direct_session_profile_refs_select_the_packaged_worker(selection, profile):
    manager, selected, _, _ = selection
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': profile}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is selected


@pytest.mark.parametrize('profile', [
    '',
    '   ',
    None,
    123,
    'git+https://user:pass@example.invalid/bundle@main',
    'git+ssh://example.invalid/bundle@main',
    'http://example.invalid/bundle.yaml',
    'file://remote.invalid/share/bundle.yaml',
    'file://[bad',
    'file://',
    'file://localhost',
    'bad-registered-alias',
])
def test_invalid_direct_session_profile_refs_fail_closed(selection, profile):
    from amplifier_web.consumer_runtime import configuration_references

    manager, selected, _, config = selection
    config.registrations['bad-registered-alias'] = 'http://example.invalid/bad.yaml'
    assert configuration_references(selected, config, [profile], allow_custom_bundles=True) is None
    if isinstance(profile, str) and profile:
        session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': profile}
        assert manager._consumer_runtime(None, home=manager.home, session=session) is None
    elif profile == '':
        config.active_bundle = ''
        session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': ''}
        assert manager._consumer_runtime(None, home=manager.home, session=session) is None


@pytest.mark.parametrize('extra_settings', [
    {'sources': {'modules': {'tool-custom': 'git+https://example.invalid/tool-custom@main'}}},
    {'config': {'providers': [{'module': 'provider-custom', 'source': 'git+https://example.invalid/provider-custom@main'}]}},
    {'overrides': {'openai': {'source': 'git+https://example.invalid/override-custom@main'}}},
    {'bundle': {'app': ['/custom/behavior.yaml'], 'added': {'custom': 'git+https://example.invalid/bundle@main'}}},
])
def test_mixed_valid_custom_bundle_and_uncaptured_executable_module_fails_closed(selection, extra_settings):
    manager, _, _, config = selection
    settings = {'bundle': {'added': {'custom': 'git+https://example.invalid/bundle@main'}}}
    settings.update(extra_settings)
    config.settings = settings
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is None


def test_custom_session_bundle_selects_the_packaged_worker_and_still_verifies_packaged_sources(tmp_path, monkeypatch):
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.consumer_bundles import manifest_digest
    from amplifier_web.consumer_runtime import load_runtime
    from test_consumer_runtime import bundle

    payload, uri = bundle(tmp_path)
    selected = load_runtime(payload, expected_sha256=manifest_digest(payload))
    manager = RuntimeManager()
    manager.home = tmp_path
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', str(payload))
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', selected.sha256)
    monkeypatch.setattr(manager, '_load_consumer_runtime', lambda *a, **kw: selected)

    local_bundle = tmp_path / 'my-custom-bundle'
    local_bundle.mkdir()
    (local_bundle / 'bundle.md').write_text('---\nbundle:\n  name: custom\n---\n', encoding='utf-8')
    config = SimpleNamespace(
        active_bundle='work',
        registrations={'work': uri, 'custom': str(local_bundle)},
        workspace=tmp_path,
        home=tmp_path,
        config_home=tmp_path,
        settings={
            'bundle': {'added': {'custom': str(local_bundle)}},
            'config': {'providers': [{'module': 'provider-example', 'source': uri}]},
        },
    )
    monkeypatch.setattr('amplifier_web.host.config.read_config', lambda *a, **kw: config)
    session = {'id': 'chat', 'workspace': str(tmp_path), 'bundle': 'custom'}
    assert manager._consumer_runtime(None, home=tmp_path, session=session) is selected

    # Tampering with captured packaged source bytes must fail closed even on a custom session bundle.
    packaged_file = payload / selected.sources[0]['root'] / 'bundle.md'
    packaged_file.write_text('tampered packaged source\n', encoding='utf-8')
    with pytest.raises(SourceResolutionDenied):
        manager._consumer_runtime(None, home=tmp_path, session=session)


def test_custom_bundle_with_captured_packaged_source_still_verifies_packaged_bytes(selection, monkeypatch):
    manager, selected, _, config = selection
    selected.sources = ({'uri': 'git+https://example.invalid/captured@main', 'root': 'sources/captured', 'packages': []},)
    config.settings = {
        'bundle': {
            'added': {
                'captured': 'git+https://example.invalid/captured@main',
                'custom': 'git+https://example.invalid/custom-bundle@main',
            }
        }
    }
    admitted = []
    monkeypatch.setattr(selected, 'admit', lambda uri, **kw: admitted.append(uri))
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is selected
    assert admitted == ['git+https://example.invalid/captured@main']


def test_uncaptured_session_edit_does_not_select_the_packaged_worker(selection):
    manager, _, _, _ = selection
    folder = manager.home / 'sessions/chat'
    folder.mkdir(parents=True)
    (folder / 'configuration.json').write_text(
        '{"tools":[{"module":"custom","source":"git+https://example.invalid/custom@main"}]}')
    assert manager._consumer_runtime(None, home=manager.home,
                                    session={'id': 'chat', 'workspace': str(manager.home)}) is None


def test_saved_model_settings_keep_packaged_dependencies(selection):
    manager, selected, _, _ = selection
    folder = manager.home / 'sessions/chat'
    folder.mkdir(parents=True)
    (folder / 'configuration.json').write_text(
        '{"providers":[{"module":"provider-openai","config":{"model":"example"}}]}')
    assert manager._consumer_runtime(None, home=manager.home,
                                    session={'id': 'chat', 'workspace': str(manager.home)}) is selected


def test_explicit_command_is_unchanged(selection):
    manager, _, calls, _ = selection
    manager.command = ['own-worker', '--configured']
    assert manager._command() == manager.command
    assert manager._consumer_runtime(None) is None
    assert calls == []


async def test_custom_bundle_in_packaged_runtime_does_not_fail_with_prebuilt_unavailable(tmp_path, monkeypatch):
    """A custom bundle added to settings must not trigger PrebuiltRuntimeUnavailable, while an uncaptured module still does."""
    from amplifier_foundation.sources.policy import SourceResolutionDenied
    from amplifier_web.consumer_runtime import PREBUILT_UNAVAILABLE, PackagedRuntime
    from amplifier_web.runtime import RuntimeManager

    manager = RuntimeManager()
    manager.home = tmp_path
    payload = tmp_path / 'payload'
    payload.mkdir()
    (payload / 'bundle.json').write_text('{}', encoding='utf-8')
    runtime = PackagedRuntime(
        folder=payload, sha256='a' * 64, sources=(), local_roots=(),
        manifest={'python': 'python/bin/python3.13', 'runtime': {'profiles': ['work']}},
    )
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE', str(payload))
    monkeypatch.setenv('AMPLIFIER_CONSUMER_BUNDLE_SHA256', 'a' * 64)
    monkeypatch.setattr('amplifier_web.consumer_runtime.load_runtime', lambda *a, **kw: runtime)

    custom_dir = tmp_path / 'custom-bundle'
    custom_dir.mkdir()
    (custom_dir / 'bundle.md').write_text('---\nbundle:\n  name: custom\n---\n', encoding='utf-8')
    config = SimpleNamespace(
        active_bundle='work',
        registrations={'work': 'git+https://example.invalid/work@main', 'custom': str(custom_dir)},
        workspace=tmp_path,
        home=tmp_path,
        config_home=tmp_path,
        settings={'bundle': {'added': {'custom': str(custom_dir)}}},
    )
    monkeypatch.setattr('amplifier_web.host.config.read_config', lambda *a, **kw: config)

    session = {'id': 'chat-custom', 'workspace': str(tmp_path), 'bundle': 'work'}
    selected = manager._consumer_runtime(None, home=tmp_path, session=session)
    assert selected is runtime
    # Non-executable custom bundle source falls through in admit(purpose='source'),
    # while executable package admission still denies unpackaged sources.
    assert selected.admit(str(custom_dir), base_path=tmp_path, purpose='source') is None
    with pytest.raises(SourceResolutionDenied):
        selected.admit(str(custom_dir), base_path=tmp_path, purpose='package')

    # Negative control: mixing an uncaptured executable module with the same custom bundle
    # still rejects packaged selection and surfaces PrebuiltRuntimeUnavailable during start().
    config.settings = {
        'bundle': {'added': {'custom': str(custom_dir)}},
        'sources': {'modules': {'tool-uncaptured': 'git+https://example.invalid/tool-uncaptured@main'}},
    }
    async def emit(*a, **kw):
        pass

    assert manager._consumer_runtime(None, home=tmp_path, session=session) is None
    with pytest.raises(RuntimeStartupError, match=PREBUILT_UNAVAILABLE):
        await manager.start(session, emit)
