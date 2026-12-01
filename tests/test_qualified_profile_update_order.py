"""A safe app update must qualify profile runtimes before resuming their work."""
import json
from pathlib import Path

import pytest

from amplifier_web import update_sequence
from amplifier_web.bundles import offered_profiles
from amplifier_web.host.config import read_config
from amplifier_web.runtime_profiles import configuration_key

URL = 'https://github.com/microsoft/amplifier-bundle-context-managed'
OLD, NEW = 'a' * 40, 'b' * 40


def prepared_profiles(home, *, status='selected', ref='main'):
    generation = 'c' * 32
    receipt = home / 'updates/releases' / generation
    receipt.mkdir(parents=True, exist_ok=True)
    (home / 'updates/active.json').write_text(json.dumps({'current': generation}))
    config = read_config(home, home=home, global_only=True)
    qualified = {'profiles': offered_profiles(config),
                 'configuration': configuration_key(config.settings, home, receipt)}
    (receipt / 'profiles-qualified.json').write_text(json.dumps(qualified))
    (receipt / 'runtime.lock').write_text('')
    # A prepared profile selected this source. An unrelated cached package and
    # a custom same-name source without a matching binding prove no dependency.
    selection = {'batchPaths': {'profile-context': '/immutable/profile-context'},
                 'packages': {'profile-context': {'status': status, 'url': URL,
                     'ref': ref, 'revision': OLD},
                     'unused': {'status': 'selected', 'url': 'https://example.invalid/unused', 'ref': 'main'}}}
    (receipt / 'selected-source-declarations.json').write_text(json.dumps(selection))
    return receipt, config


@pytest.mark.parametrize('case', ['qualified', 'changed-settings', 'different-profiles', 'legacy', 'local', 'pin'])
def test_only_current_qualified_profile_sources_join_included_tier(tmp_path, monkeypatch, case):
    monkeypatch.setattr(update_sequence, 'included_sources', lambda: (set(), []))
    receipt, config = prepared_profiles(tmp_path, status='unbound' if case == 'local' else
                                       'explicit-pin' if case == 'pin' else 'selected',
                                       ref=OLD if case == 'pin' else 'main')
    if case in {'changed-settings', 'different-profiles'}:
        path = receipt / 'profiles-qualified.json'; data = json.loads(path.read_text())
        data['configuration' if case == 'changed-settings' else 'profiles'] = 'stale' if case == 'changed-settings' else ['custom']
        path.write_text(json.dumps(data))
    if case == 'legacy':
        (receipt / 'selected-source-declarations.json').unlink()
    selected = update_sequence.app_selection(tmp_path, config=config)
    row = {'id': 'context', 'kind': 'bundle / module', 'url': URL,
           'ref': OLD if case == 'pin' else 'main', 'current': OLD,
           'status': 'pinned' if case == 'pin' else 'not_checked', 'eligible': case != 'pin'}
    other = {**row, 'id': 'custom-same-name', 'url': 'https://example.invalid/custom', 'ref': 'main'}
    rows = update_sequence.classify(tmp_path, [row, other], selection=selected)
    assert row['updateTier'] == ('included' if case in {'qualified', 'pin'} else 'other')
    assert other['updateTier'] == 'other'
    assert not any(r.get('url') == 'https://example.invalid/unused' for r in rows)
    if case == 'pin':
        assert row['ref'] == OLD and row['status'] == 'pinned' and not row['eligible']


@pytest.mark.parametrize('relocated_source', [False, True])
def test_staged_copy_uses_the_same_serving_profile_witness(tmp_path, relocated_source):
    from amplifier_web.host.config import amplifier_home
    home = tmp_path / 'app'
    if relocated_source:
        shared = amplifier_home() / 'settings.yaml'
        shared.parent.mkdir(parents=True, exist_ok=True)
        shared.write_text(json.dumps({'sources': {'modules': {
            'custom-helper': str(home / 'foundation/cache/local-helper')}}}))
    prepared_profiles(home)
    selection = update_sequence.app_selection(home)
    stage = home / 'updates/releases' / ('d' * 32)
    (stage / 'shared-config').mkdir(parents=True)
    shared = amplifier_home() / 'settings.yaml'
    (stage / 'shared-config/settings.yaml').write_text(
        shared.read_text().replace(str(home), str(stage)) if shared.exists() else '{}')
    update_sequence.verify_app_selection(type('Manager', (), {'home': home})(),
        [{'kind': 'bundle / module', 'appSelection': selection['witness']}], stage=stage)
