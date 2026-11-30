"""Optional support affects new declarations, never existing worker receipts."""
import json
import sys
from types import ModuleType, SimpleNamespace
import tomllib
from unittest.mock import AsyncMock, Mock

import pytest

from amplifier_web import app_features, app_updates, runtime_environment as environments
from test_app_features import helper_manager, managed, packaged_app

QUALIFIED_BROWSER = {'ownedExecutable': '/owned/browsers/chromium/chrome',
    'selectedExecutable': '/owned/browsers/chromium/chrome', 'selection': 'owned',
    'launchArgs': [], 'blankLaunchVerified': True}




def test_shared_library_does_not_claim_old_chat_provider_has_decision_support(monkeypatch):
    present = {'amplifier-lib-decisions', 'amplifier-module-provider-openai', 'amplifier-module-provider-jev'}
    def distribution(name):
        if name not in present:
            raise app_updates.metadata.PackageNotFoundError(name)
        return SimpleNamespace(entry_points=[SimpleNamespace(group='amplifier.decision_backends')]
            if name == 'amplifier-module-provider-jev' else [])
    monkeypatch.setattr(app_updates.metadata, 'distribution', distribution)
    assert app_updates.installed_extras() == ['decisions-jev']


@pytest.mark.parametrize('feature,package', [
    ('decisions-openai', 'amplifier-module-provider-openai'),
    ('decisions-azure', 'amplifier-module-provider-azure-openai'),
    ('decisions-jev', 'amplifier-module-provider-jev'),
    ('decisions-local', 'amplifier-module-provider-local-decisions'),
])
def test_selected_decision_support_reaches_only_new_worker_declarations(tmp_path, monkeypatch, feature, package):
    old = environments.declared_manifest(extras=[])
    receipt = environments.receipt_directory(tmp_path)
    receipt.mkdir(parents=True)
    (receipt / 'runtime.toml').write_bytes(old)
    (receipt / 'runtime.lock').write_text('version = 1\n')
    monkeypatch.setattr(app_updates, 'installed_extras', lambda: [feature])
    current = environments.declared_manifest()
    manifest = tomllib.loads(current.decode())
    assert sum(value.split('[')[0] == package for value in manifest['project']['dependencies']) == 1
    assert manifest['tool']['uv']['sources'][package] == {
        'git': 'https://github.com/microsoft/' + package, 'rev': 'main'}
    assert '[inference]' not in current.decode() and '[server]' not in current.decode()
    # Installed support is not permission to modify an already-qualified runtime.
    assert environments.manifest_content(tmp_path) == old
    assert (receipt / 'runtime.lock').read_text() == 'version = 1\n'
    inventory = environments.inventory(tmp_path, installed={}, graph=[])
    assert any(row['id'] == 'runtime:environment' and row['status'] == 'update' for row in inventory)


def test_decision_support_keeps_explicit_provider_source_policy(monkeypatch):
    content = environments.declared_manifest(extras=['decisions-openai'])
    updated = environments.augmented_manifest(content, [{
        'kind': 'runtime dependency', 'package': 'amplifier-module-provider-openai',
        'url': 'https://example.invalid/owned-provider', 'ref': 'a' * 40, 'current': 'a' * 40,
        'provenance': 'installed Git distribution',
    }])
    source = tomllib.loads(updated.decode())['tool']['uv']['sources']['amplifier-module-provider-openai']
    assert source == {'git': 'https://example.invalid/owned-provider', 'rev': 'a' * 40}


@pytest.mark.parametrize('feature', ['decisions-openai', 'decisions-azure', 'decisions-jev', 'decisions-local'])
def test_support_pack_is_additive_and_has_an_exact_restart_receipt(helper_manager, packaged_app, monkeypatch, feature):
    original = app_features.metadata.distribution
    def distribution(name):
        if name != 'amplifier-unified':raise app_features.metadata.PackageNotFoundError(name)
        return original(name)
    monkeypatch.setattr(app_features.metadata, 'distribution', distribution)
    selected = app_features.selection(helper_manager, feature, 'request-pack')
    assert selected['extras'] == sorted([feature, 'tui'])
    assert app_features.validate_selection(helper_manager, selected, selected['extras']) == selected['extras']
    target = {'version': selected['hostApp']['version'], 'revision': selected['hostApp']['revision'],
              'featureSelection': selected, 'dependencyDigest': 'f' * 64}
    assert app_features.valid_restart_selection(target)
    selected['feature'] = 'decisions-local' if feature != 'decisions-local' else 'decisions-openai'
    assert not app_features.valid_restart_selection(target)


def test_adding_decisions_to_old_provider_requires_explicit_component_update(monkeypatch):
    monkeypatch.setattr(app_features.metadata, 'distribution', lambda _: SimpleNamespace(entry_points=[]))
    with pytest.raises(ValueError, match='preserves existing component revisions'):
        app_features.require_provider_support('decisions-openai')
    monkeypatch.setattr(app_features.metadata, 'distribution', lambda _: SimpleNamespace(
        entry_points=[SimpleNamespace(group='amplifier.decision_backends')]))
    app_features.require_provider_support('decisions-openai')
