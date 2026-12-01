"""Receipts of older updaters stay readable; their retired features are not offered."""
import copy
from importlib import metadata
from pathlib import Path
import tomllib
from types import SimpleNamespace

import pytest

from amplifier_web import app_features, app_optional_features, app_updates


ROOT = Path(__file__).parents[1]


def test_retired_extras_are_not_declared_and_not_current_features(monkeypatch):
    # Only updaters before 0.137.0 requested these extras, and they update to
    # 0.137.5 first. That release declares them; no later one does.
    project = tomllib.loads((ROOT / 'pyproject.toml').read_text())['project']
    assert not {'native-desktop', 'managed-browser'} & set(project['optional-dependencies'])
    assert not any('playwright' in value or 'tool-computer-use' in value or 'bundle-ui-use' in value
                   for value in [*project['dependencies'],
                                 *(item for values in project['optional-dependencies'].values() for item in values)])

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
