"""Older update admission remains truthful without restoring control features."""
import copy
from importlib import metadata, util
from pathlib import Path
import sys
import tomllib
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_features, app_optional_features, app_updates


ROOT = Path(__file__).parents[1]


def test_native_probe_marker_is_importable_but_cannot_observe():
    path = ROOT / 'compat/update-probe/amplifier_module_tool_computer_use/foreground.py'
    spec = util.spec_from_file_location('retired_foreground_probe', path)
    module = util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.local_observer)
    assert issubclass(module.ForegroundUnavailable, RuntimeError)
    with pytest.raises(module.ForegroundUnavailable, match='Amplifier Reach through Computers'):
        module.local_observer()


def test_retired_extras_are_admission_only_not_current_features(monkeypatch):
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
    assert project['optional-dependencies']['native-desktop'] == []
    browser = project['optional-dependencies']['managed-browser']
    assert len(browser) == 1 and browser[0].startswith('playwright')
    assert not any('playwright' in value or 'tool-computer-use' in value
                   or 'bundle-ui-use' in value for value in project['dependencies'])

    # Even when an older installation has these distributions, the next updater
    # does not carry them forward or offer the retired feature-install action.
    def installed(name):
        if name in {'playwright', 'amplifier-module-tool-computer-use'}:
            return SimpleNamespace(entry_points=[])
        raise metadata.PackageNotFoundError(name)

    monkeypatch.setattr(app_optional_features.metadata, 'distribution', installed)
    assert app_optional_features.installed_extras() == []
    for feature in ('native-desktop', 'managed-browser'):
        assert feature not in app_features.FEATURES
        with pytest.raises(ValueError, match='Unsupported optional application features'):
            app_updates.validated_extras([feature])


@pytest.fixture
def migrated_receipt(monkeypatch):
    from amplifier_web import app_replacement
    app = {'name': 'amplifier-unified', 'version': '1.0.0',
           'url': app_updates.SOURCE, 'revision': 'a' * 40}
    dependencies = [{'name': 'playwright', 'version': '1.65.2'}]
    proof = {'app': app, 'extras': ['managed-browser', 'native-desktop', 'tui'],
             'dependencyDigest': app_updates.components.digest(dependencies)}
    target = {'version': app['version'], 'revision': app['revision'],
              'sourceInstanceId': 'older-host', 'qualification': proof}
    manager = SimpleNamespace()
    monkeypatch.setattr(app_features, 'running_application', lambda _: copy.deepcopy(app))
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: ['tui'])
    monkeypatch.setattr(app_updates.components, 'installed_graph', lambda: copy.deepcopy(dependencies))
    return app_replacement, manager, target, app, dependencies


def test_restart_keeps_original_extras_but_matches_only_current_capabilities(migrated_receipt):
    replacement, manager, target, _, _ = migrated_receipt
    original = copy.deepcopy(target)
    assert replacement.qualified(target)
    assert replacement.matches_running(manager, target)
    assert target == original


@pytest.mark.parametrize('change', ['unknown', 'duplicate', 'missing-current', 'digest', 'revision'])
def test_retired_extra_mapping_does_not_relax_other_restart_proofs(migrated_receipt, change):
    replacement, manager, target, _, _ = migrated_receipt
    proof = target['qualification']
    if change == 'unknown':
        proof['extras'].append('invented-feature')
    elif change == 'duplicate':
        proof['extras'].append('native-desktop')
    elif change == 'missing-current':
        proof['extras'].remove('tui')
    elif change == 'digest':
        proof['dependencyDigest'] = 'b' * 64
    else:
        proof['app']['revision'] = 'b' * 40
    assert not replacement.matches_running(manager, target)


def test_artifact_capture_preserves_retired_extra_receipt_and_exact_binding(monkeypatch, tmp_path):
    from amplifier_web import app_release_artifacts, application_generations, update_readiness
    package = Path(update_readiness.__file__).parent.resolve()
    artifact = {'url': app_updates.SOURCE + '/releases/download/v1.0.0/amplifier_unified-1.0.0-py3-none-any.whl',
                'sha256': 'b' * 64, 'path': str(tmp_path / 'amplifier_unified-1.0.0-py3-none-any.whl')}
    app = {'name': 'amplifier-unified', 'version': '1.0.0',
           'url': app_updates.SOURCE, 'revision': 'a' * 40,
           'delivery': {key: artifact[key] for key in ('url', 'sha256')}}
    proof = {'app': app, 'extras': ['managed-browser', 'native-desktop'],
             'artifact': artifact, 'dependencyDigest': 'c' * 64}
    raw = {'name': 'amplifier-unified', 'version': '1.0.0',
           'direct': {'url': Path(artifact['path']).as_uri(), 'archive_info': {}},
           'stamp': {'schema': 1, 'repository': app_release_artifacts.REPOSITORY,
                     'version': '1.0.0', 'revision': 'a' * 40}}
    binding = {'prefix': str(tmp_path), 'digest': 'd' * 64}
    manager = SimpleNamespace(running_identity={'version': '1.0.0', 'revision': 'a' * 40})
    monkeypatch.setattr(update_readiness.metadata, 'distribution',
                        lambda _: SimpleNamespace(locate_file=lambda _: package))
    monkeypatch.setattr(app_release_artifacts, 'distribution_row', lambda _: raw)
    monkeypatch.setattr(application_generations, 'bootstrap_identity', lambda _: binding)
    original = copy.deepcopy(proof)
    result = update_readiness._observed_artifact(manager, proof, binding)
    assert result['qualification'] == original == proof
    assert result['app'] == app and result['artifact'] == artifact
    assert update_readiness._observed_artifact(manager, proof, {**binding, 'digest': 'e' * 64}) is None
    proof['extras'].append('invented-feature')
    with pytest.raises(ValueError, match='Unsupported optional application features'):
        update_readiness._observed_artifact(manager, proof, binding)


@pytest.fixture
def browser_probe(monkeypatch, tmp_path):
    executable = tmp_path / 'owned-browser'
    executable.write_text('fixture executable')
    executable.chmod(0o700)
    page = SimpleNamespace(url='about:blank')
    context = SimpleNamespace(new_page=AsyncMock(return_value=page))
    browser = SimpleNamespace(new_context=AsyncMock(return_value=context), close=AsyncMock())
    chromium = SimpleNamespace(executable_path=str(executable), launch=AsyncMock(return_value=browser))
    driver = SimpleNamespace(chromium=chromium)

    class PlaywrightContext:
        async def __aenter__(self):
            return driver

        async def __aexit__(self, *args):
            return False

    api = ModuleType('playwright.async_api')
    api.async_playwright = PlaywrightContext
    monkeypatch.setitem(sys.modules, 'playwright.async_api', api)
    for name in ('AMPLIFIER_UI_BROWSER', 'AMPLIFIER_UI_BROWSER_NO_SANDBOX',
                 'DTU_CHROMIUM_SINGLE_PROCESS'):
        monkeypatch.delenv(name, raising=False)
    return SimpleNamespace(executable=executable, page=page, context=context,
                           browser=browser, chromium=chromium)


async def test_legacy_browser_probe_uses_blank_owned_context_and_closes(browser_probe):
    receipt = await app_features.qualify_managed_browser()
    assert receipt == {
        'ownedExecutable': str(browser_probe.executable),
        'selectedExecutable': str(browser_probe.executable),
        'selection': 'owned', 'launchArgs': [], 'blankLaunchVerified': True,
    }
    browser_probe.chromium.launch.assert_awaited_once_with(
        executable_path=str(browser_probe.executable), headless=True, args=[], timeout=10000)
    browser_probe.browser.new_context.assert_awaited_once_with(viewport={'width': 1280, 'height': 900})
    browser_probe.context.new_page.assert_awaited_once_with()
    browser_probe.browser.close.assert_awaited_once_with()


async def test_legacy_browser_probe_requires_actual_downloaded_executable(browser_probe):
    browser_probe.executable.unlink()
    with pytest.raises(RuntimeError, match='downloaded managed browser binary is unavailable'):
        await app_features.qualify_managed_browser()
    browser_probe.chromium.launch.assert_not_called()


async def test_legacy_browser_probe_does_not_hide_launch_failure(browser_probe):
    browser_probe.chromium.launch.side_effect = RuntimeError('browser cannot start')
    with pytest.raises(RuntimeError, match='browser cannot start'):
        await app_features.qualify_managed_browser()
    browser_probe.browser.new_context.assert_not_called()


async def test_legacy_browser_probe_closes_on_unexpected_page(browser_probe):
    browser_probe.page.url = 'https://unexpected.invalid/'
    with pytest.raises(RuntimeError, match='did not open an empty page'):
        await app_features.qualify_managed_browser()
    browser_probe.browser.close.assert_awaited_once_with()


async def test_legacy_browser_probe_closes_on_context_failure(browser_probe):
    browser_probe.browser.new_context.side_effect = RuntimeError('context failed')
    with pytest.raises(RuntimeError, match='context failed'):
        await app_features.qualify_managed_browser()
    browser_probe.browser.close.assert_awaited_once_with()


async def test_legacy_browser_probe_honors_explicit_executable_without_fallback(browser_probe, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_UI_BROWSER', 'missing-owned-configured-browser')
    monkeypatch.setattr(app_features.shutil, 'which', lambda _: None)
    with pytest.raises(RuntimeError, match='explicitly configured browser executable is unavailable'):
        await app_features.qualify_managed_browser()
    browser_probe.chromium.launch.assert_not_called()


@pytest.mark.parametrize('setting,expected', [
    ('AMPLIFIER_UI_BROWSER_NO_SANDBOX', ['--no-sandbox']),
    ('DTU_CHROMIUM_SINGLE_PROCESS', ['--no-sandbox', '--single-process', '--no-zygote', '--disable-gpu']),
])
async def test_legacy_browser_probe_preserves_explicit_owner_launch_flags(browser_probe, monkeypatch, setting, expected):
    monkeypatch.setenv(setting, '1')
    receipt = await app_features.qualify_managed_browser()
    assert receipt['launchArgs'] == expected
    assert browser_probe.chromium.launch.await_args.kwargs['args'] == expected
    browser_probe.browser.close.assert_awaited_once_with()
