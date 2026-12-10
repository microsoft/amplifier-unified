from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web.consumer_runtime import PackagedRuntime
from amplifier_web.runtime import RuntimeManager, RuntimeStartupError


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
    assert command[:2] == [str(selected.python), '-B']
    assert Path(command[2]).name == 'runtime_worker.py'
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


def test_existing_component_generation_uses_its_own_preparation(selection):
    manager, _, calls, _ = selection
    assert manager._consumer_runtime('b' * 32, home=manager.home) is None
    assert calls == []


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
    expected = [] if composed and placement == 'unused-override' else [(uri, 'package' if composed else 'source')]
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
                assert (chosen, 'source') in admitted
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


@pytest.mark.parametrize('settings', [
    {'sources': {'modules': {'provider-openai': 'git+https://example.invalid/provider@custom'}}},
    {'bundle': {'added': {'custom': 'git+https://example.invalid/bundle@main'}}},
    {'config': {'providers': [{'module': 'provider-custom', 'source': 'git+https://example.invalid/custom@main'}]}},
    {'overrides': {'openai': {'source': 'git+https://example.invalid/custom@main'}}},
    {'bundle': {'app': ['/custom/behavior.yaml']}},
])
def test_uncaptured_sources_do_not_select_the_packaged_worker(selection, settings):
    manager, _, _, config = selection
    config.settings = settings
    session = {'id': 'chat', 'workspace': str(manager.home), 'bundle': 'work'}
    assert manager._consumer_runtime(None, home=manager.home, session=session) is None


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
