"""Background failures must not conceal independent checks or leak fixtures."""
import hashlib
import gzip
import importlib.util
import json
import os
from pathlib import Path
import re
import signal
import sys
import subprocess
import shutil
import pytest

import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('browser_check_runner', ROOT / 'scripts/browser_check_runner.py')
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


def current_plan():
    return runner.load_plan(ROOT, ROOT / 'tests/web/browser-checks.json')[0]


USER_JOURNEYS = tuple('journey-' + name for name in (
    'first-start first-chat drafts answer-a-question watch-work files-and-images '
    'across-workspaces with-other-people connect-tools everyday-settings '
    'protect-your-data connection-lost update return-to-work'
).split())


def user_journey_browser_additions(rows, readiness_scripts=()):
    """Validate the current host journeys before excluding historical coverage."""
    expected = [{'id': name, 'command': ['node', f'tests/web/{name}-browser.mjs'],
                 'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                         'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name}}
                for name in USER_JOURNEYS]
    scripts = {Path(row['command'][1]).name for row in expected}
    owners = [row for row in rows if row['id'] in USER_JOURNEYS
              or any(Path(part).name in scripts for part in row['command'])]
    assert owners == expected, 'user journeys: expected each exact host owner once, in order'
    assert not any(Path(part).name in scripts for part in readiness_scripts), (
        'user journeys: duplicate readiness owner')
    return set(USER_JOURNEYS)


def test_user_journeys_join_the_nightly_without_changing_existing_checks():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan = current_plan()
    additions = user_journey_browser_additions(plan['scenarios'])
    later = (transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
             | live_activity_provenance_browser_addition(plan['scenarios'])
             | inline_mermaid_browser_addition(plan['scenarios'])
             | dot_diagram_browser_addition(plan['scenarios'])
             | composer_clipboard_paste_browser_addition(plan['scenarios'])
             | accent_contrast_browser_addition(plan['scenarios'])
             | canvas_reload_browser_addition(plan['scenarios'])
             | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
             | approval_truncation_browser_addition(plan['scenarios'])
             | new_chat_default_browser_addition(plan['scenarios'])
             | saved_chat_search_browser_addition(plan['scenarios'])
             | chat_overview_agents_browser_addition(plan['scenarios'])
             | interim_spacing_browser_addition(plan['scenarios'])
             | side_chat_browser_addition(plan['scenarios']))
    assert user_journey_browser_additions(host['scenarios']) == additions
    assert host['scenarioOrder'][:len(USER_JOURNEYS)] == list(USER_JOURNEYS)
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    previous = [row for row in plan['scenarios'] if row['id'] not in additions | later]
    # All 220 accepted 432c24fc commands, environments and ordering stay exact.
    assert len(previous) == 220
    assert hashlib.sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest() == (
        '8b994ce52666e57c84536d218c2ac60b774872eab36aa22c8388fa0d2c77967a')
    assert {path.stem.removesuffix('-browser') for path in (ROOT / 'tests/web').glob(
        'journey-*-browser.mjs')} == additions
    # The normal four-part owner gives each journey one result and preserves
    # every existing scenario's part; there is no second journey workflow.
    plan_without_later = {'schemaVersion': 1, 'scenarios': [row for row in plan['scenarios'] if row['id'] not in later]}
    assigned = []
    for part in range(1, 5):
        current = runner.plan_part(plan_without_later, f'{part}/4')['scenarios']
        assigned.extend(row['id'] for row in current if row['id'] in additions)
        assert [row for row in current if row['id'] not in additions] == runner.plan_part(
            {'schemaVersion': 1, 'scenarios': previous}, f'{part}/4')['scenarios']
    assert sorted(assigned) == sorted(USER_JOURNEYS)
    assert not additions & {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'environment', 'readiness'])
def test_user_journey_owners_are_validated_before_historical_exclusion(fault):
    rows = current_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == USER_JOURNEYS[0])
    readiness = ()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append({**owner, 'id': 'duplicate-journey'})
    elif fault == 'command': owner['command'].append('--skip')
    elif fault == 'environment': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-shared'
    else: readiness = (owner['command'][1],)
    with pytest.raises(AssertionError, match='user journeys'):
        user_journey_browser_additions(rows, readiness)


def accessible_ux_owners():
    """Exact additive owners; retirement is recorded in the client, not passed."""
    names = (
        'entry65-safe-entry shell-refresh-recovery v5-extension-contracts '
        'navigation-workspace-remainders workspace-navigation-focus workspace-create-validation '
        'question-answer-focus computer-picker-focus new-draft-focus canvas-file-focus '
        'check-delivery-focus advanced-read-focus output-read-focus entry-recovery pdf-page-focus '
        'settings-reverse-tab settings-depth model-options-depth computers-scope computers-controls '
        'u03-u08-settings u04-diagnostics u05-storage u06-capacity i01-destructive-unknown-negative '
        'i07-crossfield-retained-pair u07-advanced u08-everyday work-ux-components work-ux-visible-entry'
    ).split()
    scripts = {'entry65-safe-entry': 'entry65', 'v5-extension-contracts': 'v5-extension-contract',
               'computer-picker-focus': 'computer-panel-focus', 'computers-scope': 'ui-use-scope',
               'computers-controls': 'ui-use-controls',
               'i01-destructive-unknown-negative': 'i01-destructive-unknown',
               'i07-crossfield-retained-pair': 'u06-capacity',
               'work-ux-components': 'work-ux', 'work-ux-visible-entry': 'work-entry'}
    build = {'workspace-navigation-focus', 'workspace-create-validation', 'question-answer-focus',
             'new-draft-focus', 'canvas-file-focus', 'check-delivery-focus', 'settings-reverse-tab'}
    result = [{'id': 'question-answer-host', 'command': ['node', 'tests/web/question-answer-host-browser.mjs'],
               'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                       'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/question-answer-host'}},
              {'id': 'external-question-text-host',
               'command': ['node', 'tests/web/question-answer-host-browser.mjs', '--external-text'],
               'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                       'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/external-question-text-host'}}]
    for name in names:
        env = {'entry65-safe-entry': 'ENTRY65_OUTPUT', 'u07-advanced': 'U07_BROWSER_OUTPUT'}.get(
            name, 'AMPLIFIER_TEST_ARTIFACTS')
        row = {'id': name, 'command': ['node', f'tests/{scripts.get(name, name)}-browser.mjs'],
               'env': {env: '{root}/output/browser-checks/' + name}, 'cwd': '.build/web-client'}
        if name in build:
            row['command'].append('--build')
        if name == 'i07-crossfield-retained-pair':
            row['env']['U06_BROWSER_CASE'] = 'U06.DOM.execution-crossfield'
        result.append(row)
    return result


def accessible_ux_browser_additions(rows, readiness_scripts=()):
    expected = accessible_ux_owners()
    identities = {row['id'] for row in expected}
    scripts = {Path(row['command'][1]).name for row in expected}
    owners = [row for row in rows if row['id'] in identities
              or any(Path(part).name in scripts for part in row['command'])]
    assert sorted(owners, key=lambda row: row['id']) == sorted(expected, key=lambda row: row['id']), (
        'accessible-ux: expected exact independent client and host owners')
    assert not any(Path(part).name in scripts for part in readiness_scripts), (
        'accessible-ux: duplicate readiness owner')
    assert not {'computer-panel-focus', 'ui-use-scope'} & {row['id'] for row in rows}, (
        'accessible-ux: retired controller journeys are not current coverage')
    return identities


def test_accessible_ux_composition_preserves_every_prior_owner():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan = current_plan()
    additions = accessible_ux_browser_additions(plan['scenarios'])
    later = (sidebar_preferences_browser_addition(plan['scenarios'])
             | update_channels_browser_addition(plan['scenarios'])
             | consumer_update_settings_browser_additions(plan['scenarios'])
             | user_journey_browser_additions(plan['scenarios'])
             | transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
             | live_activity_provenance_browser_addition(plan['scenarios'])
             | inline_mermaid_browser_addition(plan['scenarios'])
             | dot_diagram_browser_addition(plan['scenarios'])
             | composer_clipboard_paste_browser_addition(plan['scenarios'])
             | accent_contrast_browser_addition(plan['scenarios'])
             | canvas_reload_browser_addition(plan['scenarios'])
             | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
             | approval_truncation_browser_addition(plan['scenarios'])
             | new_chat_default_browser_addition(plan['scenarios'])
             | saved_chat_search_browser_addition(plan['scenarios'])
             | chat_overview_agents_browser_addition(plan['scenarios'])
             | interim_spacing_browser_addition(plan['scenarios'])
             | side_chat_browser_addition(plan['scenarios']))
    assert len(additions) == 32 and len(plan['scenarios']) == 215 + len(later)
    assert host['scenarioOrder'][-32:] == [row['id'] for row in accessible_ux_owners()]
    previous = [row['id'] for row in plan['scenarios'] if row['id'] not in additions | later]
    assert len(previous) == 183
    assert hashlib.sha256(json.dumps(previous).encode()).hexdigest() == (
        '289d5ad07022c0cc177fa29d9a17de61864f6f8cbccd439abb0800935d4ab701')
    assert not additions & {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('identity', [row['id'] for row in accessible_ux_owners()])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'cwd', 'environment', 'readiness'])
def test_accessible_ux_rejects_mutated_owner_before_historical_exclusion(identity, fault):
    rows = accessible_ux_owners()
    assert len(accessible_ux_browser_additions(rows)) == 32
    owner = next(row for row in rows if row['id'] == identity)
    readiness = ()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': 'duplicate'})
    elif fault == 'command':
        owner['command'].append('--skip')
    elif fault == 'cwd':
        owner['cwd'] = 'wrong-owner'
    elif fault == 'environment':
        owner['env']['UNEXPECTED'] = '1'
    else:
        readiness = (owner['command'][1],)
    with pytest.raises(AssertionError, match='accessible-ux'):
        accessible_ux_browser_additions(rows, readiness)


def before_control_retirement(order):
    """Compare frozen order hashes allowing only the retired host-owned check."""
    assert 'desktop-readiness' not in order
    historical = list(order)
    position = historical.index('surface-context') + 1
    assert historical[position] == 'memory-personalization'
    historical.insert(position, 'desktop-readiness')
    return historical


def queued_messages_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'queued-messages', current=True)


def sidebar_preferences_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'sidebar-preferences', current=True)


def transcript_overflow_lifecycle_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'transcript-overflow-lifecycle', current=True)


def live_activity_provenance_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'live-activity-provenance', current=True)


def inline_mermaid_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'inline-mermaid', current=True)


def dot_diagram_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'dot-diagram', current=True)


def composer_clipboard_paste_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'composer-clipboard-paste', current=True)


def accent_contrast_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'accent-contrast', current=True)


def canvas_reload_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'canvas-reload', current=True)


def retry_and_work_sync_boundary_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'retry-and-work-sync-boundary', current=True)


def approval_truncation_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'approval-truncation', current=True)


def new_chat_default_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'new-chat-default', current=True)


def chat_overview_agents_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'chat-overview-agents', current=True)


def interim_spacing_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'interim-spacing', current=True)


def side_chat_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(
        rows, readiness_scripts, 'side-chat', current=True)


def saved_chat_search_browser_addition(rows, readiness_scripts=()):
    name = 'saved-chat-search'
    script = 'tests/chat-search-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name},
                'cwd': '.build/web-client'}
    owners = [row for row in rows if row['id'] == name or script in row['command']]
    assert owners == [expected], f'{name}: expected one exact selected-client owner'
    if script in readiness_scripts:
        # coverage_paths() gives the host's tests/web/chat-search-browser.mjs, a
        # different journey, this same spelling. It must stay its only readiness run.
        plan = json.loads((ROOT / 'tests/web/readiness-checks.json').read_text())
        host, = [row for row in plan['scenarios'] if row['id'] == 'chat-search']
        assert host['command'] == ['node', 'tests/web/chat-search-browser.mjs'] and 'cwd' not in host
        workflow = yaml.load((ROOT / '.github/workflows/public-readiness.yml').read_text(),
                             Loader=yaml.BaseLoader)
        runs = [line for _, line in readiness_commands(workflow['jobs']['critical']['steps'])
                if Path(script).name in line]
        assert runs == [f'node {script}'], f'{name}: duplicate readiness owner'
    return {name}


def consumer_update_settings_browser_additions(rows, readiness_scripts=()):
    """Validate the three new client owners before excluding historical coverage."""
    scripts = {'settings-search': 'settings-search',
               'consumer-update-action': 'update-action',
               'preference-reset': 'preference-reset'}
    for name, stem in scripts.items():
        script = f'tests/{stem}-browser.mjs'
        expected = {'id': name, 'command': ['node', script],
                    'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name},
                    'cwd': '.build/web-client'}
        owners = [row for row in rows if row['id'] == name
                  or any(Path(part).name == Path(script).name for part in row['command'])]
        assert owners == [expected], f'{name}: expected one exact selected-client owner'
        assert not any(Path(part).name == Path(script).name for part in readiness_scripts), (
            f'{name}: duplicate readiness owner')
    return set(scripts)


def test_consumer_update_and_settings_preserve_every_prior_owner_and_order():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    plan, proof = runner.load_plan(ROOT, host_path)
    additions = consumer_update_settings_browser_additions(plan['scenarios'])
    assert additions == {'settings-search', 'consumer-update-action', 'preference-reset'}
    client_path = source_test('tests/settings-search-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    for name, script, previous, following in (
        ('settings-search', 'tests/settings-search-browser.mjs', 'settings', 'installation-repair'),
        ('preference-reset', 'tests/preference-reset-browser.mjs', 'installation-repair',
         'configuration-recovery-components'),
        ('consumer-update-action', 'tests/update-action-browser.mjs', 'queued-messages',
         'update-message-delivery'),
    ):
        expected = {'id': name, 'command': ['node', script],
                    'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name}}
        def owns(row):
            return row['id'] == name or any(Path(part).name == Path(script).name for part in row['command'])
        assert not any(owns(row) for row in host['scenarios'])
        assert [row for row in client['scenarios'] if owns(row)] == [expected]
        assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
        index = host['scenarioOrder'].index(name)
        assert host['scenarioOrder'][index - 1:index + 2] == [previous, name, following]
        assert host['scenarioOrder'].count(name) == 1
        assert (client_path.parent / Path(script).name).is_file()
    journeys = (user_journey_browser_additions(plan['scenarios'])
                | transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
                | live_activity_provenance_browser_addition(plan['scenarios'])
                | inline_mermaid_browser_addition(plan['scenarios'])
                | dot_diagram_browser_addition(plan['scenarios'])
                | composer_clipboard_paste_browser_addition(plan['scenarios'])
                | accent_contrast_browser_addition(plan['scenarios'])
                | canvas_reload_browser_addition(plan['scenarios'])
                | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
                | approval_truncation_browser_addition(plan['scenarios'])
                | new_chat_default_browser_addition(plan['scenarios'])
                | saved_chat_search_browser_addition(plan['scenarios'])
                | chat_overview_agents_browser_addition(plan['scenarios'])
                | interim_spacing_browser_addition(plan['scenarios'])
                | side_chat_browser_addition(plan['scenarios']))
    previous = [row['id'] for row in plan['scenarios'] if row['id'] not in additions | journeys]
    # Accepted .41/d8e37b28 order: no existing owner is removed or moved.
    assert len(previous) == len(set(previous)) == 217
    assert hashlib.sha256(json.dumps(previous).encode()).hexdigest() == (
        'c438a5dff2a5bd3ea1e2c0a16b23a2f0d9e1c546621ae1da8df9ff8c8a01dcf8')
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert len(plan['scenarios']) == 217 + len(additions) + len(journeys)
    assert not additions & {row['id'] for row in coverage_plan()['scenarios']}
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}


@pytest.mark.parametrize('name', ['settings-search', 'consumer-update-action', 'preference-reset'])
@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'renamed-duplicate', 'renamed', 'command', 'extra-argument',
    'missing-env', 'environment', 'extra-env', 'cwd', 'missing-cwd', 'host-copy',
    'readiness', 'host-readiness', 'prepared-readiness',
])
def test_consumer_update_and_settings_refuse_changed_owners_before_exclusion(monkeypatch, name, fault):
    plan = current_plan()
    rows = plan['scenarios']
    assert consumer_update_settings_browser_additions(rows) == {
        'settings-search', 'consumer-update-action', 'preference-reset'}
    owner = next(row for row in rows if row['id'] == name)
    script = owner['command'][1]
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed-duplicate': rows.append({**owner, 'id': 'renamed-copy'})
    elif fault == 'renamed': owner['id'] += '-other'
    elif fault == 'command': owner['command'] = ['node', 'tests/other.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'missing-env': owner.pop('env')
    elif fault == 'environment': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'extra-env': owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd': owner.pop('cwd')
    elif fault == 'host-copy':
        rows.append({'id': 'host-copy', 'command': ['node', 'tests/web/' + Path(script).name]})
    elif fault == 'readiness': readiness.add(script)
    elif fault == 'host-readiness': readiness.add('tests/web/' + Path(script).name)
    else: readiness.add('.build/web-client/' + script)
    with pytest.raises(AssertionError, match=name):
        consumer_update_settings_browser_additions(rows, readiness)
    if not readiness:
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match=name):
            coverage_plan()


@pytest.mark.parametrize('name', ['settings-search', 'consumer-update-action', 'preference-reset'])
@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_consumer_update_and_settings_order_cannot_drop_or_repeat_owner(tmp_path, name, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].append(scenario(name, 'pass'))
    host_plan['scenarioOrder'].append(name)
    if fault == 'omitted': host_plan['scenarioOrder'].remove(name)
    else: host_plan['scenarioOrder'].append(name)
    host.write_text(json.dumps(host_plan))
    client.write_text(json.dumps(client_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


def update_channels_browser_addition(rows, readiness_scripts=()):
    """The real settings/Stop journey has one maintained host owner."""
    name = 'update-channels'
    script = 'tests/web/update-channels-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name}}
    owners = [row for row in rows if row['id'] == name
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'update-channels: expected one exact host owner'
    assert not any(Path(part).name == Path(script).name for part in readiness_scripts), (
        'update-channels: duplicate readiness owner')
    return {name}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'cwd', 'environment', 'readiness'])
def test_update_channels_requires_exact_host_owner(fault):
    rows = current_plan()['scenarios']
    assert update_channels_browser_addition(rows) == {'update-channels'}
    owner = next(row for row in rows if row['id'] == 'update-channels')
    readiness = ()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append({**owner, 'id': 'renamed-copy'})
    elif fault == 'command': owner['command'].append('--skip')
    elif fault == 'cwd': owner['cwd'] = '.build/web-client'
    elif fault == 'environment': owner['env']['UNEXPECTED'] = '1'
    else: readiness = (owner['command'][1],)
    with pytest.raises(AssertionError, match='update-channels'):
        update_channels_browser_addition(rows, readiness)


@pytest.mark.parametrize('identity', ['queued-messages', 'sidebar-preferences'])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'renamed-duplicate',
                                  'command', 'cwd', 'environment', 'readiness'])
def test_selected_additive_client_journey_requires_exact_owner(identity, fault):
    rows = current_plan()['scenarios']
    validate = lambda rows, readiness=(): selected_client_browser_addition(
        rows, readiness, identity, current=True)
    assert validate(rows) == {identity}
    owner = next(row for row in rows if row['id'] == identity)
    readiness = ()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed-duplicate':
        rows.append({**owner, 'id': 'another-name'})
    elif fault == 'command':
        owner['command'].append('--skip')
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    elif fault == 'environment':
        owner['env']['UNEXPECTED'] = '1'
    else:
        readiness = (f'tests/{identity}-browser.mjs',)
    with pytest.raises(AssertionError, match=identity):
        validate(rows, readiness)


def suggestion_readiness_browser_addition(rows, readiness_scripts=()):
    """Prove the actual host journey before subtracting historical coverage."""
    script = 'tests/web/suggestion-readiness-browser.mjs'
    expected = {'id': 'suggestion-readiness', 'command': ['node', script]}
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'suggestion-readiness: expected one exact host owner'
    assert not any(Path(part).name == Path(script).name for part in readiness_scripts), (
        'suggestion-readiness: duplicate readiness owner')
    return {expected['id']}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'renamed-duplicate',
                                  'command', 'cwd', 'environment', 'readiness'])
def test_suggestion_readiness_owner_refuses_missing_duplicate_or_changed_journey(fault):
    row = {'id': 'suggestion-readiness',
           'command': ['node', 'tests/web/suggestion-readiness-browser.mjs']}
    rows = [row]
    readiness = ()
    assert suggestion_readiness_browser_addition(rows) == {'suggestion-readiness'}
    if fault == 'missing':
        rows.clear()
    elif fault == 'duplicate':
        rows.append(dict(row))
    elif fault == 'renamed-duplicate':
        rows.append({**row, 'id': 'another-name'})
    elif fault == 'command':
        row['command'].append('--skip-installed')
    elif fault == 'cwd':
        row['cwd'] = '.build/web-client'
    elif fault == 'environment':
        row['env'] = {'UNEXPECTED': '1'}
    else:
        readiness = ('tests/suggestion-readiness-browser.mjs',)
    with pytest.raises(AssertionError, match='suggestion-readiness'):
        suggestion_readiness_browser_addition(rows, readiness)


def test_suggestion_readiness_keeps_all_prior_registry_rows_and_order():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan = current_plan()
    assert suggestion_readiness_browser_addition(host['scenarios']) == {'suggestion-readiness'}
    assert suggestion_readiness_browser_addition(plan['scenarios']) == {'suggestion-readiness'}
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert [name for name in host['scenarioOrder']
            if name not in queued_messages_browser_addition(plan['scenarios'])
            | accessible_ux_browser_additions(plan['scenarios'])][-3:] == [
        'transcript-suggestion-mounted', 'transcript-suggestion-boot', 'suggestion-readiness']
    assert 'suggestion-readiness' not in {row['id'] for row in coverage_plan()['scenarios']}


def coverage_paths(value):
    """Compare frozen coverage identities independently of their new directories."""
    return value.replace('../../tests/web/', 'tests/').replace('.build/web-client/tests/', 'tests/').replace('tests/web/', 'tests/')


def current_layout_commands(source):
    # Workflow wrappers retain a deliberate historical-target branch. Inventory
    # the current owner once; the old branch is not a second automatic journey.
    return re.sub(r'(?ms)^[ \t]*if test -f tests/web/package\.json; then\n(.*?)^[ \t]*else\n.*?^[ \t]*fi[ \t]*$',
                  r'\1', source)


def coverage_plan():
    plan = current_plan()
    # Validate the new independent client mode before comparing the unchanged
    # historical inventory. Its exact owner is checked separately below.
    retained_ids = retained_update_recovery_browser_addition(plan['scenarios'])
    appearance_ids = appearance_lifecycle_browser_addition(plan['scenarios'])
    responsive_ids = sidebar_responsive_browser_addition(plan['scenarios'])
    notices_ids = shared_notices_motion_browser_addition(plan['scenarios'])
    preview_ids = attachment_preview_browser_addition(plan['scenarios'])
    approval_ids = external_approval_browser_addition(plan['scenarios'])
    multiparty_ids = external_multiparty_browser_addition(plan['scenarios'])
    shared_room_ids = shared_room_browser_addition(plan['scenarios'])
    repair_ids = installation_repair_browser_addition(plan['scenarios'])
    layout_ids = layout_return_browser_additions(plan['scenarios'])
    pass2_ids = layout_pass2_browser_additions(plan['scenarios'])
    changelog_ids = changelog_days_browser_addition(plan['scenarios'])
    activity_ids = retained_activity_browser_addition(plan['scenarios'])
    context_ids = context_degradation_browser_addition(plan['scenarios'])
    later_ids = (update_configuration_hold_browser_addition(plan['scenarios'])
                      | browser_additions_after_update_configuration_hold(plan['scenarios']))
    rows = []
    for row in plan['scenarios']:
        if row['id'] in retained_ids | appearance_ids | responsive_ids | notices_ids | preview_ids | approval_ids | multiparty_ids | shared_room_ids | repair_ids | layout_ids | pass2_ids | changelog_ids | activity_ids | context_ids | later_ids:
            continue
        row = {**row, 'command': [coverage_paths(part) for part in row['command']]}
        row.pop('cwd', None)
        if row['id'] == 'configuration-recovery-components':
            # Both halves remain required by the current registry; only the old
            # inventory spelling is normalized for the frozen coverage oracle.
            assert row['command'] == ['node', '--test', 'tests/configuration-recovery.test.mjs',
                                      'tests/configuration-recovery-observer.test.mjs']
            row['command'] = row['command'][:-1]
        rows.append(row)
    return {**plan, 'scenarios': rows}


def source_test(path):
    name = str(path).removeprefix('frontend/tests/').removeprefix('tests/')
    host = ROOT / 'tests/web' / name
    if host.is_file():
        return host
    selection = json.loads((ROOT / 'components/web-client.source.json').read_text())
    client = ROOT / '.build/web-client'
    if not client.exists() and selection['delivery']['type'] == 'directory':
        client = ROOT / selection['delivery']['path']
    return client / 'tests' / name


def test_repository_registry_is_prepared_before_coverage_and_dependency_installs():
    workflow = yaml.safe_load((ROOT / '.github/workflows/browser-checks.yml').read_text())
    steps = workflow['jobs']['browser']['steps']
    prepare = next(i for i, step in enumerate(steps)
                   if step.get('name') == 'Prepare selected client source for host checks')
    initialize = next(i for i, step in enumerate(steps)
                      if step.get('name') == 'Record intended coverage before dependency setup')
    node = next(i for i, step in enumerate(steps)
                if step.get('uses', '').startswith('actions/setup-node@'))
    python = next(i for i, step in enumerate(steps)
                  if step.get('uses', '').startswith('actions/setup-python@'))
    installs = [i for i, step in enumerate(steps)
                if 'uv sync --locked' in step.get('run', '') or 'npm ci --prefix' in step.get('run', '')]
    assert python < node < prepare < initialize < min(installs)
    assert 'python scripts/web_client_build.py prepare' in steps[prepare]['run']
    assert '--plan tests/web/browser-checks.json' in steps[initialize]['run']


def execute(tmp_path, rows, **kwargs):
    (tmp_path / '.build/web-client').mkdir(parents=True, exist_ok=True)
    output = tmp_path / 'results'
    code = runner.run_scenarios(tmp_path, {'schemaVersion': 1, 'scenarios': rows}, output,
                                provenance={'revision': 'a' * 40}, **kwargs)
    return code, json.loads((output / 'results.json').read_text()), output


def scenario(name, source):
    return {'id': name, 'command': [sys.executable, '-c', source]}


def test_failed_check_continues_and_keeps_original_failure_and_logs(tmp_path):
    code, report, output = execute(tmp_path, [scenario('fails', 'print("original failure");raise SystemExit(7)'),
                                             scenario('passes', 'print("independent result")')])
    assert code == 1 and report['complete'] and not report['passed']
    assert [row['status'] for row in report['scenarios']] == ['failed', 'passed']
    assert report['scenarios'][0]['exitCode'] == 7
    assert 'original failure' in (output / 'fails.log').read_text()
    assert 'independent result' in (output / 'passes.log').read_text()
    assert report['source']['revision'] == 'a' * 40


@pytest.mark.parametrize('detached', [False, True])
def test_owned_orphan_is_reaped_and_reported_before_next_check(tmp_path, detached):
    pid = tmp_path / 'child.pid'
    source = ('import subprocess,sys;from pathlib import Path;'
              f'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session={detached!r});Path({str(pid)!r}).write_text(str(p.pid))')
    code, report, _ = execute(tmp_path, [scenario('leaks', source), scenario('next', 'pass')])
    assert code == 1 and report['scenarios'][0]['cleanup']['terminated'] == 1, report['scenarios'][0]['cleanup']
    observed = report['scenarios'][0]['cleanup']['observedBeforeTermination']
    assert len(observed) == 1 and observed[0]['pid'] == int(pid.read_text())
    assert observed[0]['startTime'].isdigit()
    assert observed[0]['executable'] == Path(sys.executable).resolve().name
    assert set(observed[0]) == {'pid', 'startTime', 'parentPid', 'processGroup', 'executable'}
    assert report['scenarios'][1]['status'] == 'passed'
    stat = Path('/proc') / pid.read_text() / 'stat'
    assert not stat.exists() or stat.read_text().rsplit(')', 1)[1].split()[0] == 'Z'


def test_uncertain_cleanup_stops_and_records_unrun_without_false_cascade(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, 'retire_group', lambda group, token, preexisting: {'remaining': [123], 'terminated': 1})
    code, report, _ = execute(tmp_path, [scenario('first', 'pass'), scenario('must-not-run', 'raise Exception("not reached")')])
    assert code == 1 and not report['complete']
    assert report['scenarios'][1]['status'] == 'unrun'
    assert report['scenarios'][1]['reason'] == 'unsafe_cleanup'
    assert not (tmp_path / 'results/must-not-run.log').exists()


def test_cleanup_identity_details_are_bounded_without_reducing_failure_count(monkeypatch):
    identities = {-pid: '1' for pid in range(1, 41)}
    snapshots = iter([{}, identities, {}])
    monkeypatch.setattr(runner, 'owned_members', lambda *args, **kwargs: next(snapshots))
    cleanup = runner.retire_group(-1, 'synthetic')
    assert cleanup['terminated'] == 40 and cleanup['remaining'] == []
    assert len(cleanup['observedBeforeTermination']) == 32
    assert cleanup['omittedProcessDetails'] == 8


def test_last_successful_exit_with_unreadable_ownership_still_fails(tmp_path, monkeypatch):
    def unavailable(*args):
        raise PermissionError('Cannot prove process ownership')
    monkeypatch.setattr(runner, 'retire_group', unavailable)
    code, report, _ = execute(tmp_path, [scenario('last', 'pass')])
    assert code == 1 and not report['passed']
    assert report['scenarios'][0]['status'] == 'failed'
    assert report['scenarios'][0]['cleanup']['remaining'] == ['unknown']


def test_timeout_kills_only_owned_process_and_next_check_runs(tmp_path):
    code, report, _ = execute(tmp_path, [scenario('timeout', 'import time;time.sleep(60)'),
                                        scenario('after', 'pass')], case_timeout=.15)
    assert code == 1 and report['scenarios'][0]['reason'] == 'timeout'
    assert report['scenarios'][0]['cleanup']['remaining'] == []
    assert report['scenarios'][1]['status'] == 'passed'


def test_cleanup_does_not_signal_an_unrelated_live_process(tmp_path):
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'], start_new_session=True)
    try:
        code, report, _ = execute(tmp_path, [scenario('passes', 'pass')])
        assert code == 0 and unrelated.poll() is None
        assert report['scenarios'][0]['cleanup']['terminated'] == 0
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=2)


def test_preexisting_unreadable_process_does_not_block_independent_checks(tmp_path, monkeypatch):
    unrelated = subprocess.Popen([sys.executable, '-c',
        'import ctypes,time;ctypes.CDLL(None).prctl(4,0,0,0,0);print("ready",flush=True);time.sleep(60)'],
        stdout=subprocess.PIPE, start_new_session=True)
    try:
        assert unrelated.stdout.readline() == b'ready\n'
        path = Path('/proc') / str(unrelated.pid) / 'environ'
        original_open = Path.open
        attempted = []
        def protected(self, *args, **kwargs):
            if self == path:
                attempted.append(True)
                raise PermissionError('Unrelated protected process')
            return original_open(self, *args, **kwargs)
        # Kernel restrictions vary with container capabilities. This preserves
        # the real process/start identity while making the denial deterministic.
        monkeypatch.setattr(Path, 'open', protected)
        code, report, _ = execute(tmp_path, [scenario('first', 'pass'), scenario('last', 'pass')])
        assert code == 0 and report['passed'] and report['complete']
        assert not attempted and unrelated.poll() is None
        assert all(row['cleanup'] == {'remaining': [], 'terminated': 0} for row in report['scenarios'])
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=2)


@pytest.mark.parametrize('detached', [False, True])
def test_new_protected_process_in_preexisting_session_preserves_owned_cleanup(tmp_path, monkeypatch, detached):
    trigger, ready, stop = [tmp_path / name for name in ('trigger', 'unrelated.json', 'stop')]
    own = tmp_path / 'owned.json'
    source = f'''
import json,subprocess,sys,time
from pathlib import Path
child = None
try:
    print('ready', flush=True)
    while not Path({str(trigger)!r}).exists() and not Path({str(stop)!r}).exists(): time.sleep(.01)
    if not Path({str(stop)!r}).exists():
        child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        fields = Path(f'/proc/{{child.pid}}/stat').read_text().rsplit(')',1)[1].split()
        Path({str(ready)!r}).write_text(json.dumps({{'pid':child.pid,'birth':fields[19],'session':fields[3]}}))
    while not Path({str(stop)!r}).exists(): time.sleep(.01)
finally:
    if child is not None:
        child.terminate()
        child.wait(timeout=3)
'''
    leader = subprocess.Popen([sys.executable, '-c', source], start_new_session=True, stdout=subprocess.PIPE)
    original_open = Path.open
    denied = []
    def protected(self, *args, **kwargs):
        if self.name == 'environ' and ready.exists() and self.parent.name == str(json.loads(ready.read_text())['pid']):
            denied.append(True)
            raise PermissionError('Concurrent unrelated protected process')
        return original_open(self, *args, **kwargs)
    try:
        assert leader.stdout.readline() == b'ready\n'
        monkeypatch.setattr(Path, 'open', protected)
        scenario_source = ('import json,subprocess,sys,time;from pathlib import Path;'
            f'Path({str(trigger)!r}).touch();'
            f'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session={detached!r});'
            'birth=Path(f"/proc/{p.pid}/stat").read_text().rsplit(")",1)[1].split()[19];'
            f'Path({str(own)!r}).write_text(json.dumps({{"pid":p.pid,"birth":birth}}));'
            f'\nwhile not Path({str(ready)!r}).exists(): time.sleep(.01)')
        code, report, _ = execute(tmp_path, [scenario('leaks', scenario_source), scenario('next', 'pass')])
        assert denied and code == 1 and report['complete']
        assert report['scenarios'][0]['cleanup']['terminated'] == 1
        assert report['scenarios'][0]['cleanup']['remaining'] == []
        assert report['scenarios'][1]['status'] == 'passed'
        other = json.loads(ready.read_text())
        fields = Path(f'/proc/{other["pid"]}/stat').read_text().rsplit(')',1)[1].split()
        assert fields[0] != 'Z' and fields[19] == other['birth'] and fields[3] == str(leader.pid)
        assert leader.poll() is None
    finally:
        stop.touch()
        try:
            leader.wait(timeout=5)
        finally:
            finish_nested_fixture_identities((own, ready))
            if leader.poll() is None:
                leader.kill()  # Exact test-owned Popen, never the excluded identities.
                leader.wait(timeout=3)
            leader.stdout.close()


@pytest.mark.parametrize('fault', [None, 'unknown-leader', 'reused-target',
    'changed-target', 'changed-session', 'leader-not-session', 'leader-zombie',
    'leader-reused', 'leader-reused-after', 'leader-vanished', 'target-vanished', 'leader-unreadable'])
def test_denied_process_session_exclusion_requires_stable_live_identities(monkeypatch, fault):
    from types import SimpleNamespace
    target, leader = Path('/proc/91001'), Path('/proc/90001')
    previous = {90001: '100'}
    if fault == 'unknown-leader': previous = {}
    if fault == 'reused-target': previous[91001] = '199'
    counts = {target: 0, leader: 0}
    denial = PermissionError('Original unreadable environment')
    originals = {name: getattr(Path, name) for name in ('read_text', 'open', 'stat', 'iterdir')}
    def read(path, *args, **kwargs):
        if path not in (target / 'stat', leader / 'stat'):
            return originals['read_text'](path, *args, **kwargs)
        process = path.parent
        counts[process] += 1
        nth = counts[process]
        if fault == 'leader-vanished' and process == leader or fault == 'target-vanished' and process == target and nth == 3:
            raise FileNotFoundError('Identity vanished during proof')
        if fault == 'leader-unreadable' and process == leader:
            raise PermissionError('Leader unavailable')
        fields = ['0'] * 20
        fields[0], fields[3], fields[19] = 'S', '90001', '200' if process == target else '100'
        if fault == 'changed-target' and process == target and nth == 3: fields[19] = '201'
        if fault == 'changed-session' and process == target and nth == 3: fields[3] = '91001'
        if fault == 'leader-not-session' and process == leader: fields[3] = '80001'
        if fault == 'leader-zombie' and process == leader: fields[0] = 'Z'
        if fault == 'leader-reused' and process == leader: fields[19] = '101'
        if fault == 'leader-reused-after' and process == leader and nth == 2: fields[19] = '101'
        return f'{process.name} (unrelated) ' + ' '.join(fields)
    def denied(path, *args, **kwargs):
        if path == target / 'environ':
            raise denial
        return originals['open'](path, *args, **kwargs)
    monkeypatch.setattr(Path, 'iterdir', lambda path: iter([target]) if path == Path('/proc') else originals['iterdir'](path))
    monkeypatch.setattr(Path, 'stat', lambda path, *args, **kwargs:
                        SimpleNamespace(st_uid=os.geteuid()) if path == target else originals['stat'](path, *args, **kwargs))
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(Path, 'open', denied)
    if fault:
        with pytest.raises(PermissionError) as raised:
            runner.owned_members(88000, 'a' * 32, {}, previous)
        assert raised.value is denial
    else:
        assert runner.owned_members(88000, 'a' * 32, {}, previous) == {}
        assert counts == {target: 3, leader: 2}  # Existing scan/denial plus three bounded rechecks.


@pytest.mark.parametrize('outcome', ['owned', 'unrelated', 'zombie', 'absent', 'reused',
    'uid-changed', 'stat-denied', 'persistent', 'slow-denial', 'slow-identity', 'slow-uid',
    'slow-readable', 'reuse-during-read', 'close-denied'])
def test_transient_environment_denial_needs_fresh_identity_and_original_ownership(monkeypatch, outcome):
    import io
    from types import SimpleNamespace
    target = Path('/proc/91001')
    token, denial = 'a' * 32, PermissionError('Original denial')
    clock, opens, sleeps = [0.0], [], []
    originals = {name: getattr(Path, name) for name in ('read_text', 'open', 'stat', 'iterdir')}
    def read(path, *args, **kwargs):
        if path != target / 'stat':
            return originals['read_text'](path, *args, **kwargs)
        if clock[0] and outcome == 'absent':
            raise FileNotFoundError('The exact process exited')
        if clock[0] and outcome == 'stat-denied':
            raise PermissionError('Identity cannot be read')
        if clock[0] and outcome == 'slow-identity': clock[0] = .025
        fields = ['0'] * 20
        fields[0], fields[3], fields[19] = 'S', '91001', '200'
        if clock[0] and outcome == 'zombie': fields[0] = 'Z'
        if (clock[0] and outcome == 'reused') or (len(opens) == 2 and outcome == 'reuse-during-read'):
            fields[19] = '201'
        return '91001 (process) ' + ' '.join(fields)
    def uid(path, *args, **kwargs):
        if path == target:
            if clock[0] and outcome == 'slow-uid': clock[0] = .025
            return SimpleNamespace(st_uid=os.geteuid() + int(bool(clock[0]) and outcome == 'uid-changed'))
        return originals['stat'](path, *args, **kwargs)
    def environment(path, *args, **kwargs):
        if path != target / 'environ':
            return originals['open'](path, *args, **kwargs)
        opens.append(clock[0])
        if outcome == 'slow-denial': clock[0] = .025
        if len(opens) == 2 and outcome == 'slow-readable': clock[0] = .025
        if len(opens) == 1 or outcome in {'persistent', 'slow-denial'}:
            raise denial
        raw = b'OTHER=value\0' if outcome == 'unrelated' else (runner.OWNER_ENV + '=' + token + '\0').encode()
        class Stream(io.BytesIO):
            def __exit__(self, *args):
                super().__exit__(*args)
                if outcome == 'close-denied': raise denial
        return Stream(raw)
    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
    monkeypatch.setattr(Path, 'iterdir', lambda path: iter([target]) if path == Path('/proc') else originals['iterdir'](path))
    monkeypatch.setattr(Path, 'read_text', read)
    monkeypatch.setattr(Path, 'stat', uid)
    monkeypatch.setattr(Path, 'open', environment)
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(runner.time, 'sleep', sleep)
    if outcome in {'owned', 'unrelated', 'zombie', 'absent'}:
        assert runner.owned_members(88000, token, {}, {}, deadline=.025) == ({91001: '200'} if outcome == 'owned' else {})
    else:
        with pytest.raises(PermissionError):
            runner.owned_members(88000, token, {}, {}, deadline=.025)
    assert clock[0] <= .025 and sum(sleeps) <= .025
    assert len(opens) == (3 if outcome in {'persistent', 'close-denied'} else
                          2 if outcome in {'owned', 'unrelated', 'slow-readable', 'reuse-during-read'} else 1)


def test_new_unreadable_identity_is_not_exempt_and_stops_coverage(tmp_path, monkeypatch):
    ready = tmp_path / 'owned.pid'
    source = ('import subprocess,sys,json;from pathlib import Path;'
              'p=subprocess.Popen([sys.executable,"-c","import time;time.sleep(60)"],start_new_session=True);'
              'birth=Path(f"/proc/{p.pid}/stat").read_text().rsplit(")",1)[1].split()[19];'
              f'Path({str(ready)!r}).write_text(json.dumps({{"pid":p.pid,"birth":birth}}))')
    original_open = Path.open
    def protected(self, *args, **kwargs):
        if self.name == 'environ' and ready.exists() and self.parent.name == str(json.loads(ready.read_text())['pid']):
            raise PermissionError('New potentially owned process')
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', protected)
    try:
        code, report, _ = execute(tmp_path, [scenario('new-protected', source), scenario('not-run', 'pass')])
        assert code == 1 and not report['complete']
        assert report['scenarios'][0]['cleanup']['remaining'] == ['unknown']
        assert report['scenarios'][1]['reason'] == 'unsafe_cleanup'
    finally:
        if ready.exists():
            # Test owns this exact child; the runner correctly refused to infer
            # its ownership from an unreadable environment.
            child = json.loads(ready.read_text())
            handle = os.pidfd_open(child['pid'])
            try:
                birth = Path(f'/proc/{child["pid"]}/stat').read_text().rsplit(')', 1)[1].split()[19]
                assert birth == child['birth']
                signal.pidfd_send_signal(handle, signal.SIGKILL)
            finally:
                os.close(handle)


def test_reused_pid_requires_fresh_proof_but_known_owner_precedes_baseline(monkeypatch):
    own = Path('/proc') / str(os.getpid())
    birth = (own / 'stat').read_text().rsplit(')', 1)[1].split()[19]
    original_open = Path.open
    def protected(self, *args, **kwargs):
        if self == own / 'environ':
            raise PermissionError('Reused PID must be inspected')
        return original_open(self, *args, **kwargs)
    monkeypatch.setattr(Path, 'open', protected)
    baseline = runner.process_identities()
    baseline[os.getpid()] = str(int(birth) - 1)
    with pytest.raises(PermissionError):
        runner.owned_members(-1, 'unused', {}, baseline)
    assert runner.owned_members(-1, 'unused', {os.getpid(): birth}, baseline)[os.getpid()] == birth


def test_budget_never_claims_unexecuted_checks_passed(tmp_path):
    code, report, _ = execute(tmp_path, [scenario('not-started', 'pass')], budget=0)
    assert code == 1 and not report['complete']
    assert report['scenarios'][0]['status'] == 'unrun'
    assert report['scenarios'][0]['reason'] == 'budget_exhausted'


def test_running_and_unrun_coverage_is_durable_before_execution(tmp_path):
    proof = tmp_path / 'results/results.json'
    source = (f'import json;from pathlib import Path;r=json.loads(Path({str(proof)!r}).read_text());'
              'assert [x["status"] for x in r["scenarios"]] == ["running","unrun"];assert not r["complete"]')
    code, report, _ = execute(tmp_path, [scenario('reads-proof', source), scenario('last', 'pass')])
    assert code == 0 and report['complete'] and report['passed']


def test_cancellation_reaps_current_and_marks_remainder_unrun(tmp_path):
    source = 'import os,signal,time;os.kill(os.getppid(),signal.SIGTERM);time.sleep(60)'
    code, report, _ = execute(tmp_path, [scenario('cancel', source), scenario('later', 'pass')])
    assert code == 1 and not report['complete']
    assert report['scenarios'][0]['reason'] == 'cancelled'
    assert report['scenarios'][0]['cleanup']['remaining'] == []
    assert report['scenarios'][1]['status'] == 'unrun'


def test_cli_initialization_and_execution_record_exact_source_and_plan(tmp_path):
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'frontend').mkdir()
    shutil.copy(ROOT / 'scripts/browser_check_runner.py', tmp_path / 'scripts/browser_check_runner.py')
    plan = tmp_path / 'plan.json'
    plan.write_text(json.dumps({'schemaVersion': 1, 'scenarios': [scenario('control', 'pass')]}))
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path, stderr=subprocess.DEVNULL).decode().strip()
    git('init', '-q')
    git('add', '.')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'Synthetic runner source')
    command = [sys.executable, 'scripts/browser_check_runner.py', '--plan', 'plan.json', '--output', 'evidence']
    subprocess.run([*command, '--initialize'], cwd=tmp_path, check=True)
    initial = json.loads((tmp_path / 'evidence/results.json').read_text())
    assert not initial['passed'] and not initial['complete']
    assert initial['scenarios'][0]['status'] == 'unrun'
    subprocess.run(command, cwd=tmp_path, check=True)
    result = json.loads((tmp_path / 'evidence/results.json').read_text())
    assert result['passed'] and result['source']['revision'] == git('rev-parse', 'HEAD')
    assert result['source']['tree'] == git('rev-parse', 'HEAD^{tree}')
    assert result['source']['planSha256'] == hashlib.sha256(plan.read_bytes()).hexdigest()


def test_existing_scenario_commands_environments_and_distinct_modes_are_preserved():
    plan = coverage_plan()
    rows = runner.validate_plan(plan)
    canvas_additions = canvas_browser_additions(rows, set())
    fixture_additions = ready_and_question_browser_additions(rows, set())
    context_addition = context_inspector_browser_addition(rows, set())
    immediate_addition = immediate_direction_browser_addition(rows, set())
    waiting_addition = navigation_waiting_browser_addition(rows, set())
    delivery_addition = delivery_warning_browser_addition(rows, set())
    navigation_ids = agent_navigation_browser_additions(rows, set())
    sidebar_ids = sidebar_controls_browser_addition(rows, set())
    client_addition_ids = input_status_and_action_spacing_browser_additions(rows, set())
    lifecycle_additions = [
        {'id': 'session-health-request-failure',
         'command': ['node', 'tests/session-health-browser.mjs', '--request-failure']},
        {'id': 'session-health-completed-runtime-fault',
         'command': ['node', 'tests/session-health-browser.mjs', '--completed-runtime-fault']},
    ]
    lifecycle_ids = {row['id'] for row in lifecycle_additions}
    assert [row for row in rows if row['id'] in lifecycle_ids] == lifecycle_additions
    historical_rows = [row for row in rows
                       if row['id'] not in navigation_ids | sidebar_ids | client_addition_ids | lifecycle_ids
                       and not (canvas_additions | fixture_additions | context_addition | immediate_addition | delivery_addition | waiting_addition).intersection(row['command'])]
    # Expanded exact .149 workflow invocations, including compound npm scripts.
    # Deliberate coverage changes must update this migration oracle explicitly.
    additions = {
        "state-stream": {},
        "client-traffic": {"AMPLIFIER_TEST_ARTIFACTS": "{root}/output/browser-checks/client-traffic"},
        "assignment-adoption": {},
        "delegate-work-stream": {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/delegate-work-stream'},
        "request-cancellation": {},
        'provider-selection': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/provider-selection'},
        'provider-native': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/provider-native',
                            'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
        'diagram-navigation': {'DIAGRAM_EVIDENCE': '{root}/output/browser-checks/diagram-navigation/report.json'},
        'chat-shortcuts': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/chat-shortcuts'},
        'automation-hub': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/automation-hub'},
        'cross-workspace-handoff': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/cross-workspace-handoff'},
        'chat-reference': {'CHAT_REFERENCE_EVIDENCE_DIR': '{root}/output/browser-checks/chat-reference'},
        'peer-attribution': {'AMPLIFIER_TEST_BUILT_STATIC': '1'},
        'device-pairing': {},
        'settings-drafts': {},
        'testing-settings': {},
        'standard-ux-keyboard-reflow': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/standard-ux-keyboard-reflow'},
        'approval-layout': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/approval-layout'},
        'approval-lifecycle': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/approval-lifecycle'},
        'standard-ux-connection-controls': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/standard-ux-connection-controls'},
        'standard-ux-preferences': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/standard-ux-preferences'},
        'standard-ux-privacy-effects': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/standard-ux-privacy-effects'},
        'standard-ux-voice-settings': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/standard-ux-voice-settings'},
        'smart-tool-updates': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/smart-tool-updates-artifacts'},
        'archive-feedback': {'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/archive-feedback'},
        'update-restart': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-restart-artifacts'},
        'update-effects': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-effects'},
        'sidebar-reading': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/sidebar-reading-artifacts'},
        'navigation-details-context': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/navigation-details-context-artifacts'},
        'pin-retention': {'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/pin-retention'},
        'pin-rapid-reorder': {'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/pin-rapid-reorder'},
        'workspace-shortcuts': {'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/workspace-shortcuts'},
        'destination-history': {'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/destination-history'},
        'dormant-controls': {'AMPLIFIER_DORMANT_EVIDENCE': '{root}/output/browser-checks/dormant-controls'},
        'mcp-recovery': {'MCP_RECOVERY_SCREENSHOT': '{root}/output/browser-checks/mcp-recovery.png'},
        'mcp-clients': {'MCP_RECOVERY_SCREENSHOT': '{root}/output/browser-checks/mcp-clients.png'},
        'inline-media-transition': {'EVIDENCE_DIR': '{root}/output/browser-checks/inline-media-transition'},
        'artifact-one-surface': {'ARTIFACT_EVIDENCE_DIR': '{root}/output/browser-checks/artifact-one-surface'},
        'execution-observability': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/execution-observability'},
        'test-environments': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                              'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/test-environments'},
        'access-mode': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/access-mode'},
        'adaptive-work': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/adaptive-work'},
        'attachment-consumption': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/attachment-consumption'},
        'attachment-experience': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/attachment-experience'},
        'home-sidebar': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/home-sidebar'},
        'tool-details': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/tool-details'},
        'tool-previews': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/tool-previews'},
        'shared-landing': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/shared-landing'},
        'focus-navigation': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/focus-navigation'},
        'shared-work': {'AMPLIFIER_TEST_COLD_TASK': '1', 'AMPLIFIER_TEST_OUTPUT': '{root}/output/browser-checks/shared-work'},
        'model-capacity-settings': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/model-capacity-settings'},
        'compact-composer': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/compact-composer'},
        'composer-panel-ownership': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/composer-panel-ownership'},
        'peer-preview': {'AMPLIFIER_PROOF_DIR': '{root}/output/browser-checks/peer-preview'},
        'peer-preview-header': {'AMPLIFIER_PROOF_DIR': '{root}/output/browser-checks/peer-preview-header'},
        'peer-preview-focus': {'AMPLIFIER_PROOF_DIR': '{root}/output/browser-checks/peer-preview-focus'},
        'canvas-chrome': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/canvas-chrome'},
        'canvas-close': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/canvas-close'},
        'multi-quote': {'AMPLIFIER_PROOF_DIR': '{root}/output/browser-checks/multi-quote'},
        'storage-cleanup-settings': {'AMPLIFIER_TEST_OUTPUT_DIR': '{root}/output/browser-checks/storage-cleanup-settings'},
        'chat-scroll-call-boundaries': {},
        'semantic-settings': {},
        'history-refresh': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/history-refresh'},
        'voice-work-message': {'EVIDENCE_DIR': '{root}/output/browser-checks/voice-work-message'},
        'update-message-delivery': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-message-delivery'},
        'ready': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/ready',
                  'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
        'question-transcript-fade': {
            'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/question-transcript-fade',
            'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
    }
    added = [row for row in rows if row['id'] in additions]
    assert len(added) == len(additions)
    for row in added:
        assert row['command'] == ['node', f"tests/{row['id']}-browser.mjs"]
        assert row.get('env', {}) == additions[row['id']]
    recovery_additions = [
        {'id': 'configuration-recovery-components',
         'command': ['node', '--test', 'tests/configuration-recovery.test.mjs']},
        {'id': 'configuration-recovery',
         'command': ['node', 'tests/configuration-recovery-browser.mjs'],
         'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/configuration-recovery'}},
    ]
    recovery_ids = {row['id'] for row in recovery_additions}
    assert [row for row in rows if row['id'] in recovery_ids] == recovery_additions
    original = [row for row in historical_rows if row['id'] not in additions and row['id'] not in recovery_ids]
    # The 2026-11-29 controller retirement removes this active journey. Insert
    # its exact old row only into the historical hash comparison below; it is
    # never registered, executed, or counted as passed by the current plan.
    assert 'desktop-readiness' not in {row['id'] for row in rows}
    assert not (ROOT / 'tests/web/desktop-readiness-browser.mjs').exists()
    position = next(i for i, row in enumerate(original) if row['id'] == 'surface-context') + 1
    original.insert(position, {'id': 'desktop-readiness',
                              'command': ['node', 'tests/desktop-readiness-browser.mjs']})
    assert len(original) == 65 and len(historical_rows) == 131
    # Preserve independent active coverage after that one explicit retirement.
    assert len([row for row in rows if row['id'] not in navigation_ids | sidebar_ids | client_addition_ids | lifecycle_ids | {'context-inspector-layout', 'delivery-warning', 'legacy-outbox-notice', 'delivery-reconciliation', 'delivery-new-chat', 'navigation-waiting', 'canvas-versions', 'question-resume'}]) == 137
    # Existing scenarios retain their commands; only evidence ownership changes.
    evidence = {
        'bundle': {'AMPLIFIER_BUNDLE_SCREENSHOT': '{root}/output/browser-checks/bundle-mobile.png'},
        'canonical-work': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/canonical-work'},
        'canvas-media': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/canvas-media'},
    }
    for identity, expected in evidence.items():
        assert next(row for row in original if row['id'] == identity)['env'] == expected
    original = [{key: value for key, value in row.items() if key != 'env'} if row['id'] in evidence else row for row in original]
    assert hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest() == '115d865e2934f442582f89f77bde590ebc6101cb535c841efbba8f3e2511807f'
    commands = [row['command'] for row in rows]
    assert ['node', 'tests/session-health-browser.mjs', '--context-limit', '--active-worker'] in commands
    assert ['node', 'tests/empty-host-browser.mjs', '--lost-create'] in commands
    assert all(source_test(command[2 if command[1] == '--test' else 1]).is_file()
               for command in commands)


def test_dormant_controls_has_standard_ux_and_plan_owned_evidence():
    deltas = json.loads((ROOT / 'tests/web/standard-ux-inventory-deltas.json').read_text())
    delta = next(row for row in deltas['changes'] if row['id'] == 'delta.1035')
    workflow, = delta['workflowsAdded']
    owner = 'frontend/tests/dormant-controls-browser.mjs'
    assert workflow['id'] == 'conversation.next-message-settings'
    assert owner in {row['path'] for row in workflow['existingTests']}
    # This is evidence ownership, not a claim that a browser run has passed.
    source = source_test(owner).read_text()
    assert "process.env.AMPLIFIER_DORMANT_EVIDENCE||" in source
    assert "evidenceDir+'/browser-result.json'" in source
    assert "evidenceDir+'/dormant-controls-narrow.png'" in source
    assert "evidenceDir+'/dormant-controls-desktop.png'" in source


def test_voice_refinement_has_four_additive_standard_ux_owners():
    ledger = json.loads((ROOT / 'tests/web/standard-ux-inventory-deltas.json').read_text())
    delta, = [row for row in ledger['changes'] if row['id'] == 'delta.1153']
    paths = [test['path'] for flow in delta['workflowsAdded'] for test in flow['existingTests']]
    assert len(paths) == len(set(paths)) == 4
    assert set(paths) == {f'frontend/tests/{name}-browser.mjs' for name in
                          ('chat-scroll-call-boundaries', 'semantic-settings', 'history-refresh', 'voice-work-message')}


def test_compact_composer_peer_preview_and_artifact_keep_automatic_inventory_owners():
    plan = coverage_plan()
    ledger = json.loads((ROOT / 'tests/web/standard-ux-inventory-deltas.json').read_text())
    owners = {
        'delta.compact-composer': {'compact-composer', 'composer-panel-ownership'},
        'delta.peer-preview': {'peer-preview', 'peer-preview-header', 'peer-preview-focus'},
        'delta.canvas-chrome': {'canvas-chrome'},
        'delta.multi-quote': {'multi-quote'},
        'delta.artifact-one-surface': {'artifact-one-surface'},
    }
    for identity, names in owners.items():
        delta, = [row for row in ledger['changes'] if row['id'] == identity]
        paths = {test['path'] for flow in delta['workflowsAdded'] for test in flow['existingTests']}
        assert all(f'frontend/tests/{name}-browser.mjs' in paths for name in names)
        for name in names:
            row, = [row for row in plan['scenarios'] if row['id'] == name]
            assert row['command'] == ['node', f'tests/{name}-browser.mjs']
            assert 'AMPLIFIER_TEST_PACKAGE_ROOT' not in row.get('env', {})
            assert any(f'/output/browser-checks/{name}' in value for value in row['env'].values())
    # Register the maintained keyboard regression with its existing evidence
    # writer, not a duplicate journey or a claim that runtime checks passed.
    keyboard_path = 'frontend/tests/composer-panel-ownership-browser.mjs'
    keyboard = source_test(keyboard_path).read_text()
    assert "process.env.AMPLIFIER_TEST_ARTIFACTS||" in keyboard
    assert "output+'/result.json'" in keyboard
    assert '${output}/keyboard-settings-${width}.png' in keyboard
    assert "output+'/failure.png'" in keyboard
    assert sum('{root}/output/browser-checks/composer-panel-ownership' in row.get('env', {}).values()
               for row in plan['scenarios']) == 1
    assert sum(test['path'] == keyboard_path for delta in ledger['changes']
               for flow in delta.get('workflowsAdded', []) for test in flow.get('existingTests', [])) == 1
    # Only maintained positive Peer journeys are automatic. Measurement and
    # deliberate failure modes remain opt-in qualification with raw receipts.
    for name, result_name in [('peer-preview-header', 'header-geometry.json'),
                              ('peer-preview-focus', 'focus-result.json')]:
        path = f'frontend/tests/{name}-browser.mjs'
        source = source_test(path).read_text()
        assert 'process.env.AMPLIFIER_PROOF_DIR' in source and result_name in source
        row, = [row for row in plan['scenarios'] if row['id'] == name]
        assert row['env'] == {'AMPLIFIER_PROOF_DIR': f'{{root}}/output/browser-checks/{name}'}
        assert sum(f'{{root}}/output/browser-checks/{name}' in item.get('env', {}).values()
                   for item in plan['scenarios']) == 1
        assert sum(test['path'] == path for delta in ledger['changes']
                   for flow in delta.get('workflowsAdded', []) for test in flow.get('existingTests', [])) == 1
    assert not any({'PEER_HEADER_MEASURE_ONLY', 'PEER_HEADER_NEGATIVE'} & row.get('env', {}).keys()
                   for row in plan['scenarios'])
    # Canvas chrome joins the plan, rather than replacing dirty-editor coverage.
    canvas, = [row for row in plan['scenarios'] if row['id'] == 'canvas-chrome']
    assert canvas['env'] == {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/canvas-chrome'}
    assert sum('{root}/output/browser-checks/canvas-chrome' in row.get('env', {}).values()
               for row in plan['scenarios']) == 1
    dirty, = [row for row in plan['scenarios'] if row['id'] == 'canvas-dirty']
    assert dirty == {'id': 'canvas-dirty', 'command': ['node', 'tests/canvas-dirty-browser.mjs']}


def test_workflow_keeps_independent_artifacts_and_one_full_python_owner():
    workflows = ROOT / '.github/workflows'
    browser = yaml.load((workflows / 'browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    steps = browser['jobs']['browser']['steps']
    assert any('browser_check_runner.py' in step.get('run', '') for step in steps)
    uploads = [step for step in steps if step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02']
    assert len(uploads) == 4
    by_name = {step['with']['name']: step for step in uploads}
    diagnostics_name = 'extended-browser-evidence-${{ matrix.part }}-${{ github.run_attempt }}'
    static_name = 'browser-static-${{ steps.build-source.outputs.revision }}-${{ github.run_attempt }}'
    captured_name = 'captured-frontend-build-${{ github.sha }}-${{ github.run_attempt }}'
    verdict_name = 'nightly-verdict-browser-${{ matrix.part }}-${{ inputs.revision || github.sha }}-${{ github.run_attempt }}'
    assert set(by_name) == {diagnostics_name, static_name, captured_name, verdict_name}
    assert by_name[verdict_name]['if'] == 'always()'
    assert by_name[verdict_name]['with'] == {
        'name': verdict_name, 'path': 'output/browser-checks/verdict.json', 'if-no-files-found': 'ignore'}
    assert by_name[captured_name]['if'] == "${{ inputs.captured_message_delivery && steps.frontend-build.outcome == 'success' }}"
    assert by_name[captured_name]['with']['path'] == '${{ runner.temp }}/captured-frontend-build/'
    assert by_name[captured_name]['with']['if-no-files-found'] == 'error'
    diagnostics, static = by_name[diagnostics_name], by_name[static_name]
    assert diagnostics['if'] == 'always()'
    assert diagnostics['with'] == {
        'name': diagnostics_name,
        'path': 'output/browser-checks/\noutput/active-client-performance/\noutput/state-transport-browser/\noutput/scoped-navigation/\noutput/selected-context/\noutput/multi-quote/\n',
        'if-no-files-found': 'warn',
    }
    assert static['if'] == "${{ matrix.part == 1 && steps.frontend-build.outcome == 'success' }}"
    assert static['with'] == {
        'name': static_name, 'path': 'amplifier_web/static/',
        'include-hidden-files': 'true', 'if-no-files-found': 'error',
    }
    assert set(diagnostics['with']['path'].splitlines()).isdisjoint({static['with']['path']})
    # Never replace failed-run diagnostics with a successful-build-only upload.
    # Exact names, count and paths allow the small verdict without another full archive.
    build = next(step for step in steps if step.get('id') == 'frontend-build')
    assert 'if test -f tests/web/package.json; then' in build['run']
    assert current_layout_commands(build['run']).strip() == 'python scripts/web_client_build.py build'
    assert 'npm run build --prefix frontend' in build['run']
    assert steps.index(build) < steps.index(static)
    readiness = yaml.load((workflows / 'public-readiness.yml').read_text(), Loader=yaml.BaseLoader)
    readiness_commands = '\n'.join(step.get('run', '') for step in readiness['jobs']['critical']['steps'])
    assert 'pytest' not in readiness_commands and 'npm test' not in readiness_commands
    # The nightly caller keeps the immutable revision and selects the complete
    # Python owner, rather than silently losing the removed readiness subsets.
    post = yaml.load((workflows / 'post-release.yml').read_text(), Loader=yaml.BaseLoader)
    caller = post['jobs']['python']
    assert caller['uses'] == './.github/workflows/python-checks.yml'
    assert caller['with'] == {'revision': '${{ needs.resolve.outputs.revision }}'}
    assert ' '.join(caller['if'].split()) == (
        "${{ !cancelled() && needs.resolve.outputs.identity_result == 'success' && "
        "needs.resolve.outputs.publication_status == 'published' && "
        "(github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.broad)) }}")
    python = yaml.load((workflows / 'python-checks.yml').read_text(), Loader=yaml.BaseLoader)
    job = python['jobs']['python']
    assert job['env']['CHECK_SUITE'] == "${{ inputs.suite || 'full' }}"
    complete = next(step for step in job['steps'] if step.get('name') == 'Run the complete Python suite')
    assert complete['if'] == "${{ env.CHECK_SUITE == 'full' }}"
    assert complete['run'] == ('python -u scripts/browser_check_runner.py --python-suite '
                               '--part ${{ matrix.part }}/6 --output output/python-checks')
    assert runner.PYTHON_COMMAND == ['.venv/bin/python', '-u', '-m', 'pytest', '-v', '--tb=short',
                                     '--junitxml=output/python-checks/junit.pending.xml',
                                     '--continue-on-collection-errors']


@pytest.mark.parametrize('fault', ['none', 'python-skip', 'frontend-skip', 'unrun-browser', 'missing-junit'])
def test_destination_history_evidence_gate_rejects_incomplete_results(tmp_path, monkeypatch, fault):
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    step = next(row for row in workflow['jobs']['destination-history']['steps']
                if row.get('name') == 'Require executed evidence without skips')
    assert step['if'] == '${{ always() && !inputs.settings_close_diagnostic }}'
    assert workflow['on']['workflow_dispatch']['inputs']['settings_close_diagnostic']['default'] == 'false'
    code = step['run'].removeprefix("python - <<'PY'\n").removesuffix('PY\n')
    output = tmp_path / 'output/destination-history'
    output.mkdir(parents=True)
    if fault != 'missing-junit':
        skipped = '<skipped/>' if fault == 'python-skip' else ''
        (output / 'python.xml').write_text(f'<testsuites><testsuite><testcase name="proof">{skipped}</testcase></testsuite></testsuites>')
    skip = int(fault == 'frontend-skip')
    (output / 'frontend.log').write_text(f'# tests 1\n# pass {1-skip}\n# fail 0\n# skipped {skip}\n# cancelled 0\n# todo 0\n')
    plan = [{'id': name, 'command': ['node', f'tests/{name}-browser.mjs']} for name in (
        'destination-history', 'conversation-navigation', 'archive-feedback', 'canvas-dirty', 'draft-switch', 'automation-hub')]
    (output / 'plan.json').write_text(json.dumps({'scenarios': plan}))
    rows = [{**row, 'status': 'passed', 'exitCode': 0, 'reason': None,
             'cleanup': {'remaining': [], 'terminated': 0}} for row in plan]
    if fault == 'unrun-browser':
        rows[-1]['status'] = 'unrun'
    browser = tmp_path / 'output/browser-checks'
    browser.mkdir()
    (browser / 'results.json').write_text(json.dumps({'scenarios': rows, 'complete': True, 'passed': True}))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exit:
        exec(compile(code, '<workflow-evidence-gate>', 'exec'), {})
    assert exit.value.code == (0 if fault == 'none' else 1)
    result = json.loads((output / 'qualification.json').read_text())
    assert result['passed'] is (fault == 'none')


@pytest.mark.parametrize('provider', ['provider-selection', 'provider-native'])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'different-command', 'readiness-owner'])
def test_provider_browser_additions_reject_missing_or_duplicate_ordinary_owner(provider, fault):
    plan = coverage_plan()
    script = f'tests/{provider}-browser.mjs'
    rows = plan['scenarios']
    readiness_scripts = set()
    if fault == 'missing':
        rows = [row for row in rows if script not in row['command']]
    elif fault in {'duplicate', 'different-command'}:
        rows.append({'id': provider + '-extra', 'command': ['node', script] +
                     (['--extra'] if fault == 'different-command' else [])})
    else:
        readiness_scripts.add(script)
    with pytest.raises(AssertionError, match=re.escape(script)):
        provider_browser_additions(rows, readiness_scripts)


def provider_browser_additions(rows, readiness_scripts):
    """These two source-only owners are additive, not historical baseline scripts."""
    scripts = {f'tests/{name}-browser.mjs' for name in ('provider-selection', 'provider-native')}
    for script in scripts:
        commands = [row['command'] for row in rows if script in row['command']]
        assert commands == [['node', script]], f'{script}: expected exactly one ordinary source owner'
        assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
    return scripts


def ready_and_question_browser_additions(rows, readiness_scripts):
    """Check each fixture registration before excluding its script from historical coverage."""
    scripts = set()
    for name in ('ready', 'question-transcript-fade', 'question-resume'):
        script = f'tests/{name}-browser.mjs'
        expected = {
            'id': name,
            'command': ['node', script],
            'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}',
                    'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
        }
        assert [row for row in rows if script in row['command']] == [expected], script
        assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
        scripts.add(script)
    return scripts


def appearance_lifecycle_browser_addition(rows, readiness_scripts=()):
    """Validate the exact new client owner before frozen-baseline subtraction."""
    script = 'tests/appearance-lifecycle-browser.mjs'
    expected = {
        'id': 'appearance-lifecycle', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                'AMPLIFIER_UNIFIED_ROOT': '{root}',
                'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/appearance-lifecycle'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id'] or script in row['command']]
    assert owners == [expected], f'{script}: expected one exact selected-client owner'
    assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
    return {expected['id']}


def sidebar_responsive_browser_addition(rows, readiness_scripts=()):
    """Validate both sidebar modes before subtracting only the new mode."""
    script = 'tests/sidebar-controls-browser.mjs'
    ordinary = {
        'id': 'sidebar-controls', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/sidebar-controls'},
        'cwd': '.build/web-client',
    }
    responsive = {
        'id': 'sidebar-responsive', 'command': ['node', script],
        'env': {'AMPLIFIER_SIDEBAR_RESPONSIVE': '1',
                'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/sidebar-responsive'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows
              if row['id'] in {'sidebar-controls', 'sidebar-responsive'}
              or script in row['command']
              or 'AMPLIFIER_SIDEBAR_RESPONSIVE' in row.get('env', {})]
    assert sorted(owners, key=lambda row: row['id']) == [ordinary, responsive], \
        'sidebar-controls/sidebar-responsive: expected exact ordinary and responsive selected-client owners'
    assert script not in readiness_scripts, 'sidebar-controls/sidebar-responsive: duplicate readiness owner'
    return {responsive['id']}


def test_sidebar_responsive_is_composed_once_without_replacing_ordinary_controls():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/sidebar-controls-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    name = 'sidebar-responsive'
    assert not any(row['id'] == name or 'AMPLIFIER_SIDEBAR_RESPONSIVE' in row.get('env', {})
                   for row in host['scenarios'])
    assert host['scenarioOrder'].count(name) == 1
    index = host['scenarioOrder'].index(name)
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'sidebar-controls', name, 'sidebar-preferences']
    plan = current_plan()
    assert sidebar_responsive_browser_addition(plan['scenarios']) == {name}
    for identity in ('sidebar-controls', name):
        selected, = [row for row in client['scenarios'] if row['id'] == identity]
        assert [row for row in plan['scenarios'] if row['id'] == identity] == [
            {**selected, 'cwd': '.build/web-client'}]
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command',
    'extra-argument', 'missing-mode', 'wrong-mode', 'environment',
    'wrong-artifacts', 'extra-environment', 'cwd', 'missing-cwd',
    'readiness', 'ordinary-missing', 'ordinary-mode',
])
def test_sidebar_responsive_addition_rejects_changed_or_duplicate_owner(fault):
    rows = current_plan()['scenarios']
    assert sidebar_responsive_browser_addition(rows) == {'sidebar-responsive'}
    owner = next(row for row in rows if row['id'] == 'sidebar-responsive')
    ordinary = next(row for row in rows if row['id'] == 'sidebar-controls')
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': 'sidebar-responsive-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/home-sidebar-browser.mjs'
    elif fault == 'extra-argument':
        owner['command'].append('--extra')
    elif fault == 'missing-mode':
        del owner['env']['AMPLIFIER_SIDEBAR_RESPONSIVE']
    elif fault == 'wrong-mode':
        owner['env']['AMPLIFIER_SIDEBAR_RESPONSIVE'] = '0'
    elif fault == 'environment':
        owner.pop('env')
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = ordinary['env']['AMPLIFIER_TEST_ARTIFACTS']
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd':
        owner.pop('cwd')
    elif fault == 'readiness':
        readiness.add(owner['command'][1])
    elif fault == 'ordinary-missing':
        rows.remove(ordinary)
    else:
        ordinary['env']['AMPLIFIER_SIDEBAR_RESPONSIVE'] = '1'
    with pytest.raises(AssertionError, match='sidebar-responsive'):
        sidebar_responsive_browser_addition(rows, readiness)


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'artifacts', 'root', 'cwd', 'readiness'])
def test_appearance_lifecycle_addition_rejects_missing_duplicate_or_changed_owner(fault):
    rows = [{
        'id': 'appearance-lifecycle', 'command': ['node', 'tests/appearance-lifecycle-browser.mjs'],
        'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                'AMPLIFIER_UNIFIED_ROOT': '{root}',
                'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/appearance-lifecycle'},
        'cwd': '.build/web-client',
    }]
    assert appearance_lifecycle_browser_addition(rows) == {'appearance-lifecycle'}
    owner = rows[0]
    readiness = set()
    if fault == 'missing':
        rows.clear()
    elif fault == 'duplicate':
        rows.append({**owner, 'id': 'duplicate'})
    elif fault == 'command':
        owner['command'].append('--different-mode')
    elif fault == 'artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-wrong'
    elif fault == 'root':
        del owner['env']['AMPLIFIER_UNIFIED_ROOT']
    elif fault == 'cwd':
        owner.pop('cwd')
    elif fault == 'readiness':
        readiness.add('tests/appearance-lifecycle-browser.mjs')
    with pytest.raises(AssertionError):
        appearance_lifecycle_browser_addition(rows, readiness)


@pytest.mark.parametrize('name', ['ready', 'question-transcript-fade', 'question-resume'])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'alias', 'different-command',
                                  'empty-environment', 'missing-python', 'wrong-artifacts',
                                  'managed-contract', 'readiness-owner'])
def test_ready_and_question_fixture_rejects_wrong_registration(name, fault):
    rows = coverage_plan()['scenarios']
    script = f'tests/{name}-browser.mjs'
    owner, = [row for row in rows if row['id'] == name]
    readiness_scripts = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append(dict(owner))
    elif fault == 'alias':
        rows.append({**owner, 'id': f'{name}-extra'})
    elif fault == 'different-command':
        owner['command'].append('--extra')
    elif fault == 'empty-environment':
        owner['env'] = {}
    elif fault == 'missing-python':
        del owner['env']['AMPLIFIER_TEST_PYTHON']
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/provider-native'
    elif fault == 'managed-contract':
        owner['env']['AMPLIFIER_TEST_CONTRACT'] = '/invented/contract.json'
    else:
        readiness_scripts.add(script)
    with pytest.raises(AssertionError, match=re.escape(script)):
        ready_and_question_browser_additions(rows, readiness_scripts)


@pytest.mark.parametrize('canvas', ['canvas-refresh', 'canvas-refresh-catchup'])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'different-command', 'readiness-owner',
                                 'missing-env', 'wrong-env', 'wrong-id', 'wrong-command'])
def test_canvas_browser_additions_reject_changed_or_duplicate_ordinary_owner(canvas, fault):
    rows = coverage_plan()['scenarios']
    script = f'tests/{canvas}-browser.mjs'
    owner = next(row for row in rows if row['id'] == canvas)
    readiness_scripts = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault in {'duplicate', 'different-command'}:
        rows.append({**owner, 'id': canvas + '-extra', 'command': ['node', script] +
                     (['--extra'] if fault == 'different-command' else [])})
    elif fault == 'readiness-owner':
        readiness_scripts.add(script)
    elif fault == 'missing-env':
        owner.pop('env')
    elif fault == 'wrong-env':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/other'
    elif fault == 'wrong-id':
        owner['id'] = canvas + '-renamed'
    else:
        owner['command'] = ['node', 'tests/canvas-dirty-browser.mjs']
    with pytest.raises(AssertionError, match=re.escape(script)):
        canvas_browser_additions(rows, readiness_scripts)


def delivery_warning_browser_addition(rows, readiness_scripts):
    scripts = set()
    for name in ('delivery-warning', 'legacy-outbox-notice', 'delivery-reconciliation', 'delivery-new-chat'):
        script = f'tests/{name}-browser.mjs'
        expected = {'id': name, 'command': ['node', script],
                    'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'}}
        owners = [row for row in rows if row['id'] == name or script in row['command']]
        assert owners == [expected], f'{script}: expected exactly one ordinary owner'
        assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
        scripts.add(script)
    return scripts


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'environment', 'readiness'])
@pytest.mark.parametrize('name', ['delivery-warning', 'legacy-outbox-notice', 'delivery-reconciliation', 'delivery-new-chat'])
def test_delivery_warning_browser_owner_is_exact(fault, name):
    rows = coverage_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == name)
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'command':
        owner['command'].append('--extra')
    elif fault == 'environment':
        owner['env'] = {}
    else:
        readiness.add(f'tests/{name}-browser.mjs')
    with pytest.raises(AssertionError, match=name):
        delivery_warning_browser_addition(rows, readiness)


def canvas_browser_additions(rows, readiness_scripts):
    """Validate new Canvas owners before excluding them from frozen inventories."""
    scripts = set()
    for name in ('canvas-refresh', 'canvas-refresh-catchup', 'canvas-versions'):
        script = f'tests/{name}-browser.mjs'
        owners = [row for row in rows if row['id'] == name or script in row['command']]
        expected = {'id': name, 'command': ['node', script],
                    'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'}}
        assert owners == [expected], f'{script}: expected exactly one ordinary owner with its exact environment'
        assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
        scripts.add(script)
    return scripts


def immediate_direction_browser_addition(rows, readiness_scripts):
    """Validate the new real-worker owner without changing frozen coverage."""
    script = 'tests/immediate-direction-browser.mjs'
    owners = [row for row in rows if row['id'] == 'immediate-direction' or script in row['command']]
    assert owners == [{
        'id': 'immediate-direction', 'command': ['node', script],
        'env': {'AMPLIFIER_DIRECTION_EVIDENCE': '{root}/output/browser-checks/immediate-direction',
                'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
    }], f'{script}: expected one exact ordinary source owner and environment'
    assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
    return {script}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'command', 'identity',
                                  'python', 'evidence', 'readiness'])
def test_immediate_direction_browser_owner_rejects_invalid_coverage(fault):
    rows = coverage_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == 'immediate-direction')
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': 'immediate-direction-extra'})
    elif fault == 'command':
        owner['command'] = ['node', 'tests/message-outbox-browser.mjs']
    elif fault == 'identity':
        owner['id'] = 'immediate-direction-renamed'
    elif fault == 'python':
        del owner['env']['AMPLIFIER_TEST_PYTHON']
    elif fault == 'evidence':
        owner['env']['AMPLIFIER_DIRECTION_EVIDENCE'] = '{root}/output/browser-checks/other'
    else:
        readiness.add('tests/immediate-direction-browser.mjs')
    with pytest.raises(AssertionError, match='immediate-direction'):
        immediate_direction_browser_addition(rows, readiness)


def navigation_waiting_browser_addition(rows, readiness_scripts):
    script = 'tests/navigation-waiting-browser.mjs'
    assert [row for row in rows if script in row['command']] == [{
        'id': 'navigation-waiting', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/navigation-waiting',
                'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'},
    }], 'navigation-waiting: expected one exact ordinary owner'
    assert script not in readiness_scripts, 'navigation-waiting: duplicate readiness owner'
    return {script}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'environment', 'readiness'])
def test_navigation_waiting_owner_is_distinct(fault):
    rows = coverage_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == 'navigation-waiting')
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(dict(owner))
    elif fault == 'environment': owner['env'] = {}
    else: readiness.add('tests/navigation-waiting-browser.mjs')
    with pytest.raises(AssertionError, match='navigation-waiting'):
        navigation_waiting_browser_addition(rows, readiness)


def context_inspector_browser_addition(rows, readiness_scripts):
    """New feature owner; preserve every frozen preceding coverage count."""
    scripts = set()
    for name in ('context-inspector', 'context-inspector-layout'):
        script = f'tests/{name}-browser.mjs'
        assert [row for row in rows if script in row['command']] == [{
            'id': name, 'command': ['node', script],
            'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'},
        }], f'{script}: expected one exact ordinary source owner'
        assert script not in readiness_scripts, f'{script}: duplicate readiness owner'
        scripts.add(script)
    return scripts


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'environment', 'readiness'])
@pytest.mark.parametrize('name', ['context-inspector', 'context-inspector-layout'])
def test_context_inspector_browser_owner_is_distinct(fault, name):
    rows = coverage_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == name)
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(dict(owner))
    elif fault == 'environment': owner['env'] = {}
    else: readiness.add(f'tests/{name}-browser.mjs')
    with pytest.raises(AssertionError, match='context-inspector'):
        context_inspector_browser_addition(rows, readiness)


def selected_client_browser_addition(rows, readiness_scripts, identity, *, current=False):
    """Validate the selected client's additive journey before freezing prior owners."""
    if current and identity == 'sidebar-controls':
        responsive_ids = sidebar_responsive_browser_addition(rows, readiness_scripts)
        rows = [row for row in rows if row['id'] not in responsive_ids]
    script = f'tests/{identity}-browser.mjs'
    expected = {
        'id': identity, 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{identity}'},
    }
    if current:
        expected['cwd'] = '.build/web-client'
    owners = [row for row in rows
              if row['id'] == identity or script in row['command']]
    assert owners == [expected], f'{identity}: expected one exact selected-client owner'
    assert script not in readiness_scripts, f'{identity}: duplicate readiness owner'
    return {identity}


def sidebar_controls_browser_addition(rows, readiness_scripts, *, current=False):
    return selected_client_browser_addition(rows, readiness_scripts, 'sidebar-controls', current=current)


def action_spacing_browser_addition(rows, readiness_scripts, *, current=False):
    return selected_client_browser_addition(rows, readiness_scripts, 'action-spacing', current=current)


def shared_notices_motion_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(rows, readiness_scripts, 'shared-notices-motion', current=True)


def shared_room_browser_addition(rows, readiness_scripts=()):
    return selected_client_browser_addition(rows, readiness_scripts, 'shared-room', current=True)


def changelog_days_browser_addition(rows, readiness_scripts=()):
    """Validate the sole selected-client owner before excluding frozen coverage."""
    script = 'tests/changelog-days-browser.mjs'
    expected = {
        'id': 'changelog-days', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/changelog-days'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'changelog-days: expected one exact selected-client owner'
    assert script not in readiness_scripts, 'changelog-days: duplicate readiness owner'
    return {expected['id']}


def retained_activity_browser_addition(rows, readiness_scripts=()):
    """Validate the exact selected-client badge journey before frozen exclusion."""
    script = 'tests/retained-activity-browser.mjs'
    expected = {
        'id': 'retained-activity', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/retained-activity'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'retained-activity: expected one exact selected-client owner'
    assert script not in readiness_scripts, 'retained-activity: duplicate readiness owner'
    return {expected['id']}


def context_degradation_browser_addition(rows, readiness_scripts=()):
    """Validate the exact new client owner before historical subtraction."""
    script = 'tests/context-degradation-browser.mjs'
    expected = {
        'id': 'context-degradation', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/context-degradation'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'context-degradation: expected one exact selected-client owner'
    assert script not in readiness_scripts, 'context-degradation: duplicate readiness owner'
    return {expected['id']}


def linked_instances_browser_addition(rows, readiness_scripts=()):
    """Validate the sole additive client owner before historical subtraction."""
    script = 'tests/linked-instances-browser.mjs'
    expected = {
        'id': 'linked-instances', 'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/linked-instances'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'linked-instances: expected one exact selected-client owner'
    assert not any(Path(part).name == Path(script).name for part in readiness_scripts), (
        'linked-instances: duplicate readiness owner')
    return {expected['id']}


def test_linked_instances_has_one_client_owner_and_preserves_prior_order():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/linked-instances-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    expected = {
        'id': 'linked-instances', 'command': ['node', 'tests/linked-instances-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/linked-instances'},
    }
    def owns(row):
        return row['id'] == 'linked-instances' or any(
            Path(part).name == 'linked-instances-browser.mjs' for part in row['command'])
    assert not any(owns(row) for row in host['scenarios'])
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    plan, proof = runner.load_plan(ROOT, host_path)
    assert linked_instances_browser_addition(plan['scenarios']) == {'linked-instances'}
    assert [row for row in plan['scenarios'] if owns(row)] == [
        {**expected, 'cwd': '.build/web-client'}]
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    index = host['scenarioOrder'].index('linked-instances')
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'device-pairing', 'linked-instances', 'standard-ux-keyboard-reflow']
    additions = (suggestion_readiness_browser_addition(plan['scenarios'])
                 | queued_messages_browser_addition(plan['scenarios'])
                 | sidebar_preferences_browser_addition(plan['scenarios'])
                 | update_channels_browser_addition(plan['scenarios'])
                 | consumer_update_settings_browser_additions(plan['scenarios'])
                 | user_journey_browser_additions(plan['scenarios'])
                 | transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
                 | live_activity_provenance_browser_addition(plan['scenarios'])
                 | inline_mermaid_browser_addition(plan['scenarios'])
                 | dot_diagram_browser_addition(plan['scenarios'])
                 | composer_clipboard_paste_browser_addition(plan['scenarios'])
                 | accent_contrast_browser_addition(plan['scenarios'])
                 | canvas_reload_browser_addition(plan['scenarios'])
                 | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
                 | approval_truncation_browser_addition(plan['scenarios'])
                 | new_chat_default_browser_addition(plan['scenarios'])
                 | saved_chat_search_browser_addition(plan['scenarios'])
                 | chat_overview_agents_browser_addition(plan['scenarios'])
                 | interim_spacing_browser_addition(plan['scenarios'])
                 | side_chat_browser_addition(plan['scenarios'])
                 | accessible_ux_browser_additions(plan['scenarios']))
    previous = [name for name in host['scenarioOrder']
                if name not in {'linked-instances', 'session-health-retry-preparation', 'peer-rollup'} | additions]
    assert len(previous) == len(set(previous)) == 178
    assert hashlib.sha256(json.dumps(before_control_retirement(previous)).encode()).hexdigest() == (
        '162ea1e700375b94b7ef9123f738c5475451f8e93374b9d660dd2a425d1ad9c8')
    assert len(plan['scenarios']) == len({row['id'] for row in plan['scenarios']}) == 181 + len(additions)
    assert 'linked-instances' not in {row['id'] for row in coverage_plan()['scenarios']}
    assert proof['registrySha256'] == {'unified': runner.digest(host_path),
                                      'client': runner.digest(client_path)}
    assert (client_path.parent / 'linked-instances-browser.mjs').is_file()


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'renamed-duplicate', 'renamed', 'command', 'extra-argument',
    'missing-env', 'wrong-artifacts', 'extra-env', 'cwd', 'missing-cwd',
    'host-script-duplicate', 'readiness', 'host-readiness', 'prepared-readiness',
])
def test_linked_instances_rejects_mutated_owner_before_historical_exclusion(monkeypatch, fault):
    # Independent literal fixture so malformed ownership cannot inherit a relaxed
    # registry expectation. No browser or provider is executed by these guards.
    owner = {
        'id': 'linked-instances', 'command': ['node', 'tests/linked-instances-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/linked-instances'},
        'cwd': '.build/web-client',
    }
    rows = [owner]
    assert linked_instances_browser_addition(rows) == {'linked-instances'}
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed-duplicate': rows.append({**owner, 'id': 'linked-copy'})
    elif fault == 'renamed': owner['id'] += '-other'
    elif fault == 'command': owner['command'] = ['node', 'tests/other.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'missing-env': owner.pop('env')
    elif fault == 'wrong-artifacts': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'extra-env': owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd': owner.pop('cwd')
    elif fault == 'host-script-duplicate':
        rows.append({'id': 'host-copy',
                     'command': ['node', 'tests/web/linked-instances-browser.mjs']})
    elif fault == 'readiness': readiness.add(owner['command'][1])
    elif fault == 'host-readiness': readiness.add('tests/web/linked-instances-browser.mjs')
    else: readiness.add('.build/web-client/tests/linked-instances-browser.mjs')
    with pytest.raises(AssertionError, match='linked-instances'):
        linked_instances_browser_addition(rows, readiness)
    if not readiness:
        plan = current_plan()
        plan['scenarios'] = [row for row in plan['scenarios'] if row['id'] != 'linked-instances'] + rows
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='linked-instances'):
            coverage_plan()


@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_linked_instances_assembly_order_cannot_drop_or_repeat_owner(tmp_path, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].append({
        'id': 'linked-instances', 'command': ['node', 'tests/linked-instances-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/linked-instances'},
    })
    host_plan['scenarioOrder'].append('linked-instances')
    client.write_text(json.dumps(client_plan))
    host.write_text(json.dumps(host_plan))
    plan, _ = runner.load_plan(tmp_path, host)
    assert linked_instances_browser_addition(plan['scenarios']) == {'linked-instances'}
    if fault == 'omitted': host_plan['scenarioOrder'].remove('linked-instances')
    else: host_plan['scenarioOrder'].append('linked-instances')
    host.write_text(json.dumps(host_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


def browser_additions_after_update_configuration_hold(rows, readiness_scripts=()):
    # Validate newer owners before subtracting them from the frozen inventories.
    name = 'last-reported-plan'
    script = 'tests/web/last-reported-plan-browser.mjs'
    owners = [row for row in rows if row['id'] == name
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [{'id': name, 'command': ['node', script],
                       'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'}}]
    assert coverage_paths(script) not in readiness_scripts
    extra = {
        'peer-rollup': {'command': ['node', 'tests/web/peer-rollup-browser.mjs'],
                        'env': {'PEER_PREVIEW_PARTIAL_RECEIVER': '1',
                                'AMPLIFIER_PROOF_DIR': '{root}/output/browser-checks/peer-rollup'}},
        'session-health-retry-preparation': {'command': ['node', 'tests/web/session-health-browser.mjs',
                                                          '--retry-preparation']},
    }
    for identity, body in extra.items():
        assert [row for row in rows if row['id'] == identity] == [{'id': identity, **body}]
    return ({name, *extra} | model_change_history_browser_addition(rows, readiness_scripts)
            | grouped_work_browser_addition(rows, readiness_scripts)
            | transcript_suggestion_browser_addition(rows, readiness_scripts)
            | linked_instances_browser_addition(rows, readiness_scripts)
            | suggestion_readiness_browser_addition(rows, readiness_scripts)
            | queued_messages_browser_addition(rows, readiness_scripts)
            | sidebar_preferences_browser_addition(rows, readiness_scripts)
            | update_channels_browser_addition(rows, readiness_scripts)
            | consumer_update_settings_browser_additions(rows, readiness_scripts)
            | user_journey_browser_additions(rows, readiness_scripts)
            | transcript_overflow_lifecycle_browser_addition(rows, readiness_scripts)
            | live_activity_provenance_browser_addition(rows, readiness_scripts)
            | inline_mermaid_browser_addition(rows, readiness_scripts)
            | dot_diagram_browser_addition(rows, readiness_scripts)
            | composer_clipboard_paste_browser_addition(rows, readiness_scripts)
            | accent_contrast_browser_addition(rows, readiness_scripts)
            | canvas_reload_browser_addition(rows, readiness_scripts)
            | retry_and_work_sync_boundary_browser_addition(rows, readiness_scripts)
            | approval_truncation_browser_addition(rows, readiness_scripts)
            | new_chat_default_browser_addition(rows, readiness_scripts)
            | saved_chat_search_browser_addition(rows, readiness_scripts)
            | chat_overview_agents_browser_addition(rows, readiness_scripts)
            | interim_spacing_browser_addition(rows, readiness_scripts)
            | side_chat_browser_addition(rows, readiness_scripts)
            | accessible_ux_browser_additions(rows, readiness_scripts))


def grouped_work_browser_addition(rows, readiness_scripts=()):
    name = 'grouped-work-inspector'
    script = 'tests/web/grouped-work-inspector-browser.mjs'
    owners = [row for row in rows if row['id'] == name or script in row['command']]
    assert owners == [{'id': name, 'command': ['node', script],
                       'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                               'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/' + name}}]
    assert coverage_paths(script) not in readiness_scripts
    return {name}


def model_change_history_browser_addition(rows, readiness_scripts=()):
    name = 'model-change-history'
    script = 'tests/web/model-change-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                        'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/model-change-history'}}
    owners = [row for row in rows if row['id'] == name or
              any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected]
    assert coverage_paths(script) not in readiness_scripts
    return {name}


def test_model_change_history_has_one_native_browser_owner_in_provider_sequence():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan = current_plan()
    assert model_change_history_browser_addition(host['scenarios']) == model_change_history_browser_addition(plan['scenarios'])
    order = [row['id'] for row in plan['scenarios']]
    assert order == host['scenarioOrder']
    index = order.index('model-change-history')
    assert order[index - 1:index + 2] == ['provider-selection', 'model-change-history', 'provider-native']
    assert (ROOT / 'tests/web/model-change-browser.mjs').is_file()


def update_configuration_hold_browser_addition(rows, readiness_scripts=()):
    """Require the exact host-owned update journey before historical exclusion."""
    script = 'tests/web/update-configuration-hold-browser.mjs'
    expected = {
        'id': 'update-configuration-hold', 'command': ['node', script],
        'env': {
            'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
            'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-configuration-hold',
        },
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'update-configuration-hold: expected one exact host owner'
    assert not any(Path(part).name == Path(script).name for part in readiness_scripts), (
        'update-configuration-hold: duplicate readiness owner')
    return {expected['id']}


def test_update_configuration_hold_has_one_host_owner_and_preserves_prior_order():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan = current_plan()
    identities = update_configuration_hold_browser_addition(plan['scenarios'])
    assert identities == update_configuration_hold_browser_addition(host['scenarios']) == {
        'update-configuration-hold'}
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert host['scenarioOrder'].count('update-configuration-hold') == 1
    index = host['scenarioOrder'].index('update-configuration-hold')
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'update-restart', 'update-configuration-hold', 'update-effects']
    # Exact order from 474dc80, before this sole new host scenario was added.
    later = browser_additions_after_update_configuration_hold(plan['scenarios'])
    previous = [name for name in host['scenarioOrder'] if name not in identities | later]
    assert len(previous) == len(set(previous)) == 172
    assert hashlib.sha256(json.dumps(before_control_retirement(previous)).encode()).hexdigest() == (
        '17d7f2322aa99c4b6bd51f78bd2a49f88c388ffd09e921278a75aec279acc602')
    assert len(plan['scenarios']) == 172 + len(identities) + len(later)
    assert (ROOT / 'tests/web/update-configuration-hold-browser.mjs').is_file()
    assert not identities & {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command', 'extra-argument',
    'environment', 'python', 'artifacts', 'extra-environment', 'cwd', 'client-copy',
    'readiness', 'normalized-readiness',
])
def test_update_configuration_hold_rejects_mutated_owner_before_exclusion(monkeypatch, fault):
    plan = current_plan()
    rows = plan['scenarios']
    owner = next(row for row in rows if row['id'] == 'update-configuration-hold')
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append({**owner, 'id': 'update-hold-duplicate'})
    elif fault == 'identical-duplicate': rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed': owner['id'] += '-other'
    elif fault == 'command': owner['command'] = ['node', 'tests/web/other.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'environment': owner.pop('env')
    elif fault == 'python': owner['env']['AMPLIFIER_TEST_PYTHON'] = 'python'
    elif fault == 'artifacts': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'extra-environment': owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd': owner['cwd'] = '.build/web-client'
    elif fault == 'client-copy':
        rows.append({'id': 'client-copy', 'cwd': '.build/web-client',
                     'command': ['node', 'tests/update-configuration-hold-browser.mjs']})
    elif fault == 'readiness': readiness.add(owner['command'][1])
    else: readiness.add(coverage_paths(owner['command'][1]))
    with pytest.raises(AssertionError, match='update-configuration-hold'):
        update_configuration_hold_browser_addition(rows, readiness)
    if not readiness:
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='update-configuration-hold'):
            coverage_plan()


def test_context_degradation_has_one_client_owner_and_preserves_prior_order():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    plan, _ = runner.load_plan(ROOT, host_path)
    assert context_degradation_browser_addition(plan['scenarios']) == {'context-degradation'}
    assert not any(row['id'] == 'context-degradation' for row in host['scenarios'])
    assert host['scenarioOrder'].count('context-degradation') == 1
    index = host['scenarioOrder'].index('context-degradation')
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'shared-notices-motion', 'context-degradation', 'input-status']
    later_ids = (update_configuration_hold_browser_addition(plan['scenarios'])
                      | browser_additions_after_update_configuration_hold(plan['scenarios']))
    previous = [name for name in host['scenarioOrder']
                if name not in {'context-degradation'} | later_ids]
    assert len(previous) == len(set(previous)) == 171
    assert hashlib.sha256(json.dumps(before_control_retirement(previous)).encode()).hexdigest() == (
        'fb68878eafdfb0410141ac5237253e6510be1f261d831db154106ee1eda378d1')
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert 'context-degradation' not in {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'renamed', 'command', 'extra-argument', 'environment',
    'cwd', 'host-copy', 'readiness',
])
def test_context_degradation_rejects_mutated_owner_before_exclusion(monkeypatch, fault):
    plan = current_plan()
    rows = plan['scenarios']
    owner = next(row for row in rows if row['id'] == 'context-degradation')
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed': owner['id'] += '-other'
    elif fault == 'command': owner['command'] = ['node', 'tests/other.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'environment': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    elif fault == 'host-copy':
        rows.append({'id': 'host-copy', 'command': ['node', 'tests/web/context-degradation-browser.mjs']})
    else: readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match='context-degradation'):
        context_degradation_browser_addition(rows, readiness)
    if fault != 'readiness':
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='context-degradation'):
            coverage_plan()


def test_retained_activity_is_composed_once_and_preserves_all_prior_scenario_order():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/retained-activity-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    expected = {
        'id': 'retained-activity', 'command': ['node', 'tests/retained-activity-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/retained-activity'},
    }
    def owns(row):
        return row['id'] == 'retained-activity' or any(
            Path(part).name == 'retained-activity-browser.mjs' for part in row['command'])
    assert not any(owns(row) for row in host['scenarios'])
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count('retained-activity') == 1
    index = host['scenarioOrder'].index('retained-activity')
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'delivery-new-chat', 'retained-activity', 'canvas-media']
    plan, proof = runner.load_plan(ROOT, host_path)
    assert retained_activity_browser_addition(plan['scenarios']) == {'retained-activity'}
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    # Independent accepted 1c963e70 order: adding one owner must neither move nor
    # drop any of the 170 remaining IDs, including the original changelog placement.
    # Only desktop-readiness was retired; retain the independent historical hash.
    assert context_degradation_browser_addition(plan['scenarios']) == {'context-degradation'}
    later_ids = (update_configuration_hold_browser_addition(plan['scenarios'])
                      | browser_additions_after_update_configuration_hold(plan['scenarios']))
    preceding_order = [name for name in host['scenarioOrder']
                       if name not in {'retained-activity', 'context-degradation'} | later_ids]
    assert len(preceding_order) == len(set(preceding_order)) == 170
    assert hashlib.sha256(json.dumps(before_control_retirement(preceding_order)).encode()).hexdigest() == 'a7038948908313656b5a9017c5677406b912c89ec911c7cb5e3b704edb80177e'
    assert len([row for row in plan['scenarios']
                if row['id'] not in {'context-degradation'} | later_ids]) == 171
    assert len(plan['scenarios']) == len({row['id'] for row in plan['scenarios']}) == 172 + len(later_ids)
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}
    assert proof['clientSelectionSha256'] == runner.digest(ROOT / 'components/web-client.source.json')
    assert (client_path.parent / 'retained-activity-browser.mjs').is_file()
    assert 'retained-activity' not in {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command', 'extra-argument',
    'environment', 'wrong-artifacts', 'extra-environment', 'cwd', 'missing-cwd',
    'host-script-duplicate', 'readiness',
])
def test_retained_activity_rejects_mutated_owner_before_historical_exclusion(monkeypatch, fault):
    plan = current_plan()
    rows = plan['scenarios']
    assert retained_activity_browser_addition(rows) == {'retained-activity'}
    owner = next(row for row in rows if row['id'] == 'retained-activity')
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append({**owner, 'id': 'retained-activity-duplicate'})
    elif fault == 'identical-duplicate': rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed': owner['id'] += '-renamed'
    elif fault == 'command': owner['command'] = ['node', 'tests/other-browser.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'environment': owner.pop('env')
    elif fault == 'wrong-artifacts': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'extra-environment': owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd': owner.pop('cwd')
    elif fault == 'host-script-duplicate':
        rows.append({'id': 'retained-activity-host-copy',
                     'command': ['node', 'tests/web/retained-activity-browser.mjs']})
    else: readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match='retained-activity'):
        retained_activity_browser_addition(rows, readiness)
    if fault != 'readiness':
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='retained-activity'):
            coverage_plan()


@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_retained_activity_assembly_order_cannot_drop_or_repeat_owner(tmp_path, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].append({
        'id': 'retained-activity', 'command': ['node', 'tests/retained-activity-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/retained-activity'},
    })
    host_plan['scenarioOrder'].append('retained-activity')
    client.write_text(json.dumps(client_plan))
    host.write_text(json.dumps(host_plan))
    plan, _ = runner.load_plan(tmp_path, host)
    assert retained_activity_browser_addition(plan['scenarios']) == {'retained-activity'}
    if fault == 'omitted': host_plan['scenarioOrder'].remove('retained-activity')
    else: host_plan['scenarioOrder'].append('retained-activity')
    host.write_text(json.dumps(host_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


def test_changelog_days_is_composed_once_from_selected_client_owner():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/changelog-days-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    expected = {
        'id': 'changelog-days', 'command': ['node', 'tests/changelog-days-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/changelog-days'},
    }
    def owns(row):
        return row['id'] == 'changelog-days' or any(
            Path(part).name == 'changelog-days-browser.mjs' for part in row['command'])
    assert not any(owns(row) for row in host['scenarios'])
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count('changelog-days') == 1
    index = host['scenarioOrder'].index('changelog-days')
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'semantic-settings', 'changelog-days', 'history-refresh']
    plan, proof = runner.load_plan(ROOT, host_path)
    assert changelog_days_browser_addition(plan['scenarios']) == {'changelog-days'}
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}
    assert proof['clientSelectionSha256'] == runner.digest(ROOT / 'components/web-client.source.json')
    assert (client_path.parent / 'changelog-days-browser.mjs').is_file()
    assert 'changelog-days' not in {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'renamed', 'command', 'extra-argument',
    'environment', 'wrong-artifacts', 'extra-environment', 'cwd', 'missing-cwd',
    'host-script-duplicate', 'readiness',
])
def test_changelog_days_rejects_mutated_owner_before_historical_exclusion(monkeypatch, fault):
    plan = current_plan()
    rows = plan['scenarios']
    assert changelog_days_browser_addition(rows) == {'changelog-days'}
    owner = next(row for row in rows if row['id'] == 'changelog-days')
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(dict(owner))
    elif fault == 'renamed': owner['id'] += '-renamed'
    elif fault == 'command': owner['command'] = ['node', 'tests/other-browser.mjs']
    elif fault == 'extra-argument': owner['command'].append('--skip')
    elif fault == 'environment': owner.pop('env')
    elif fault == 'wrong-artifacts': owner['env']['AMPLIFIER_TEST_ARTIFACTS'] += '-other'
    elif fault == 'extra-environment': owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd': owner.pop('cwd')
    elif fault == 'host-script-duplicate':
        rows.append({'id': 'changelog-days-host-copy',
                     'command': ['node', 'tests/web/changelog-days-browser.mjs']})
    else: readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match='changelog-days'):
        changelog_days_browser_addition(rows, readiness)
    if fault != 'readiness':
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='changelog-days'):
            coverage_plan()


@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_changelog_days_assembly_order_cannot_drop_or_repeat_owner(tmp_path, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].append({
        'id': 'changelog-days', 'command': ['node', 'tests/changelog-days-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/changelog-days'},
    })
    host_plan['scenarioOrder'].append('changelog-days')
    client.write_text(json.dumps(client_plan))
    host.write_text(json.dumps(host_plan))
    plan, _ = runner.load_plan(tmp_path, host)
    assert changelog_days_browser_addition(plan['scenarios']) == {'changelog-days'}
    if fault == 'omitted': host_plan['scenarioOrder'].remove('changelog-days')
    else: host_plan['scenarioOrder'].append('changelog-days')
    host.write_text(json.dumps(host_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


TRANSCRIPT_SUGGESTION_BROWSER_IDS = ('transcript-suggestion-mounted', 'transcript-suggestion-boot')


def transcript_suggestion_browser_addition(rows, readiness_scripts=()):
    identities = set()
    for name in TRANSCRIPT_SUGGESTION_BROWSER_IDS:
        identities.update(selected_client_browser_addition(rows, readiness_scripts, name, current=True))
    return identities


def test_transcript_suggestion_is_composed_once_without_reordering_prior_owners():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    plan, proof = runner.load_plan(ROOT, ROOT / 'tests/web/browser-checks.json')
    names = TRANSCRIPT_SUGGESTION_BROWSER_IDS
    assert transcript_suggestion_browser_addition(plan['scenarios']) == set(names)
    assert [name for name in host['scenarioOrder']
            if name not in suggestion_readiness_browser_addition(plan['scenarios'])
            | queued_messages_browser_addition(plan['scenarios'])
            | accessible_ux_browser_additions(plan['scenarios'])][-2:] == list(names)
    client_path = source_test('tests/transcript-suggestion-boot-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    for name in names:
        script = f'tests/{name}-browser.mjs'
        expected = {'id': name, 'command': ['node', script],
                    'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'}}
        def owns(row):
            return row['id'] == name or script in row['command']
        assert host['scenarioOrder'].count(name) == 1
        assert not any(owns(row) for row in host['scenarios'])
        assert [row for row in client['scenarios'] if owns(row)] == [expected]
        assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
        assert (client_path.parent / Path(script).name).is_file()
    assert not set(names) & {row['id'] for row in coverage_plan()['scenarios']}
    assert proof['registrySha256'] == {
        'unified': runner.digest(ROOT / 'tests/web/browser-checks.json'), 'client': runner.digest(client_path)}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'renamed', 'command', 'environment', 'cwd', 'readiness'])
@pytest.mark.parametrize('name', TRANSCRIPT_SUGGESTION_BROWSER_IDS)
def test_transcript_suggestion_owner_is_validated_before_historical_exclusion(monkeypatch, fault, name):
    plan = current_plan()
    owner = next(row for row in plan['scenarios'] if row['id'] == name)
    readiness = set()
    if fault == 'missing': plan['scenarios'].remove(owner)
    elif fault == 'duplicate': plan['scenarios'].append(dict(owner))
    elif fault == 'renamed': owner['id'] += '-renamed'
    elif fault == 'command': owner['command'] = [*owner['command'], '--skip']
    elif fault == 'environment': owner['env'] = {}
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    else: readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match=name):
        transcript_suggestion_browser_addition(plan['scenarios'], readiness)
    if fault != 'readiness':
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match=name):
            coverage_plan()


def test_shared_room_is_composed_once_from_selected_client_owner():
    name = 'shared-room'
    expected = {'id': name, 'command': ['node', 'tests/shared-room-browser.mjs'],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/shared-room'}}
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/shared-room-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    def owns(row):
        return row['id'] == name or 'tests/shared-room-browser.mjs' in row['command']
    assert not any(owns(row) for row in host['scenarios'])
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count(name) == 1
    plan, proof = runner.load_plan(ROOT, host_path)
    pass2_ids = layout_pass2_browser_additions(plan['scenarios'])
    changelog_ids = changelog_days_browser_addition(plan['scenarios'])
    activity_ids = retained_activity_browser_addition(plan['scenarios'])
    suggestion_ids = transcript_suggestion_browser_addition(plan['scenarios'])
    preceding_order = [identity for identity in host['scenarioOrder'] if identity not in pass2_ids | changelog_ids | activity_ids | suggestion_ids | suggestion_readiness_browser_addition(plan['scenarios']) | queued_messages_browser_addition(plan['scenarios']) | accessible_ux_browser_additions(plan['scenarios']) | {'external-approval', 'attachment-preview'}]
    assert preceding_order[-2:] == ['external-multiparty', name]
    assert shared_room_browser_addition(plan['scenarios']) == {name}
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}
    assert (client_path.parent / 'shared-room-browser.mjs').is_file()


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'host-cwd', 'readiness'])
def test_shared_room_rejects_missing_duplicate_or_wrong_owner(fault):
    rows = current_plan()['scenarios']
    assert shared_room_browser_addition(rows) == {'shared-room'}
    owner = next(row for row in rows if row['id'] == 'shared-room')
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append(dict(owner))
    elif fault == 'host-cwd':
        owner.pop('cwd')
    else:
        readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match='shared-room'):
        shared_room_browser_addition(rows, readiness)


def external_multiparty_browser_addition(rows, readiness_scripts=()):
    """Validate the new host journey before subtracting it from frozen counts."""
    script = 'tests/web/external-multiparty-browser.mjs'
    expected = {'id': 'external-multiparty', 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                        'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/external-multiparty'}}
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'external-multiparty: expected one exact host owner'
    assert coverage_paths(script) not in readiness_scripts, 'external-multiparty: duplicate readiness owner'
    return {expected['id']}


def test_external_multiparty_is_composed_once_from_host_owner():
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    client = json.loads(source_test('tests/input-status-browser.mjs').with_name('browser-checks.json').read_text())
    name = 'external-multiparty'
    assert external_multiparty_browser_addition(host['scenarios']) == {name}
    assert host['scenarioOrder'].count(name) == 1
    assert not any(row['id'] == name or any(Path(part).name == name + '-browser.mjs'
                   for part in row['command']) for row in client['scenarios'])
    plan = current_plan()
    assert external_multiparty_browser_addition(plan['scenarios']) == {name}
    owner = next(row for row in plan['scenarios'] if row['id'] == name)
    assert (ROOT / owner['command'][1]).is_file()
    assert (ROOT / 'tests/fixtures/external_multiparty_ui_server.py').is_file()
    with pytest.raises(AssertionError, match='host owner'):
        external_multiparty_browser_addition([{**owner, 'cwd': '.build/web-client'}])


def test_shared_notices_motion_is_composed_once_from_selected_client_owner():
    name = 'shared-notices-motion'
    script = f'tests/{name}-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'}}
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test(script).with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    def owns(row):
        return row['id'] == name or any(Path(part).name == Path(script).name for part in row['command'])
    # Unified selects order only; command and environment remain client-owned.
    assert [row for row in host['scenarios'] if owns(row)] == []
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count(name) == 1
    plan, proof = runner.load_plan(ROOT, host_path)
    context_ids = context_degradation_browser_addition(plan['scenarios'])
    previous_order = [identity for identity in host['scenarioOrder'] if identity not in context_ids]
    index = previous_order.index(name)
    assert previous_order[index - 1:index + 2] == [
        'message-delivery', name, 'input-status']
    assert shared_notices_motion_browser_addition(plan['scenarios']) == {name}
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}


@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command',
    'extra-argument', 'environment', 'wrong-artifacts', 'extra-environment',
    'cwd', 'missing-cwd', 'readiness',
])
def test_shared_notices_motion_rejects_changed_or_duplicate_owner(fault):
    rows = current_plan()['scenarios']
    # Prove the guard accepts the unmodified owner before each negative case.
    assert shared_notices_motion_browser_addition(rows) == {'shared-notices-motion'}
    owner = next(row for row in rows if row['id'] == 'shared-notices-motion')
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': owner['id'] + '-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/home-sidebar-browser.mjs'
    elif fault == 'extra-argument':
        owner['command'].append('--extra')
    elif fault == 'environment':
        owner.pop('env')
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/home-sidebar'
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd':
        owner.pop('cwd')
    else:
        readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match='shared-notices-motion'):
        shared_notices_motion_browser_addition(rows, readiness)


@pytest.mark.parametrize('identity', ['sidebar-controls', 'action-spacing'])
@pytest.mark.parametrize('current', [False, True])
@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command',
    'extra-argument', 'environment', 'wrong-artifacts', 'extra-environment',
    'cwd', 'readiness',
])
def test_sidebar_controls_browser_owner_is_distinct_and_additive(identity, current, fault):
    rows = (current_plan() if current else coverage_plan())['scenarios']
    assert selected_client_browser_addition(rows, set(), identity, current=current) == {identity}
    owner = next(row for row in rows if row['id'] == identity)
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': identity + '-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/home-sidebar-browser.mjs'
    elif fault == 'extra-argument':
        owner['command'].append('--extra')
    elif fault == 'environment':
        owner['env'] = {}
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/home-sidebar'
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    else:
        readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match=identity):
        selected_client_browser_addition(rows, readiness, identity, current=current)


def input_status_and_action_spacing_browser_additions(rows, readiness_scripts, *, current=False):
    """Validate both selected-client additions before excluding frozen coverage."""
    return (selected_client_browser_addition(rows, readiness_scripts, 'input-status', current=current)
            | action_spacing_browser_addition(rows, readiness_scripts, current=current))


@pytest.mark.parametrize('current', [False, True])
def test_input_status_and_action_spacing_guard_checks_both_owners_before_exclusion(current):
    # Exercise the additive guard without claiming the old selected client
    # already owns input-status. Actual selection/order/digests are checked below.
    rows = [{'id': name, 'command': ['node', f'tests/{name}-browser.mjs'],
             'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'},
             **({'cwd': '.build/web-client'} if current else {})}
            for name in ('input-status', 'action-spacing')]
    assert input_status_and_action_spacing_browser_additions(
        rows, set(), current=current) == {'input-status', 'action-spacing'}
    for name in ('input-status', 'action-spacing'):
        owner = next(row for row in rows if row['id'] == name)
        with pytest.raises(AssertionError, match=name):
            input_status_and_action_spacing_browser_additions(
                [row for row in rows if row is not owner], set(), current=current)
        with pytest.raises(AssertionError, match=name):
            input_status_and_action_spacing_browser_additions(
                rows + [owner], set(), current=current)
        with pytest.raises(AssertionError, match=name):
            input_status_and_action_spacing_browser_additions(
                rows, {owner['command'][1]}, current=current)


@pytest.mark.parametrize('name', ['input-status', 'action-spacing'])
@pytest.mark.parametrize('current', [False, True])
@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command',
    'extra-argument', 'environment', 'wrong-artifacts', 'extra-environment',
    'cwd', 'missing-cwd', 'readiness',
])
def test_input_status_and_action_spacing_browser_owners_are_exact_and_additive(name, current, fault):
    rows = (current_plan() if current else coverage_plan())['scenarios']
    assert input_status_and_action_spacing_browser_additions(
        rows, set(), current=current) == {'input-status', 'action-spacing'}
    owner = next(row for row in rows if row['id'] == name)
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': name + '-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/home-sidebar-browser.mjs'
    elif fault == 'extra-argument':
        owner['command'].append('--extra')
    elif fault == 'environment':
        owner.pop('env')
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/other'
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd':
        # Normalized historical rows must have no cwd; current rows require it.
        if current:
            owner.pop('cwd')
        else:
            owner['cwd'] = '.build/web-client'
    else:
        readiness.add(f'tests/{name}-browser.mjs')
    with pytest.raises(AssertionError, match=name):
        input_status_and_action_spacing_browser_additions(rows, readiness, current=current)


def agent_navigation_browser_additions(rows, readiness_scripts, *, current=False):
    """Validate the two focused modes without subtracting their legacy script owner."""
    prefix = 'tests/web/' if current else 'tests/'
    expected = [
        {'id': 'agent-chat-navigation',
         'command': ['node', prefix + 'chat-library-browser.mjs', '--agent-navigation-only'],
         'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'}},
        {'id': 'agent-chat-navigation-settings',
         'command': ['node', prefix + 'settings-drafts-browser.mjs', '--agent-navigation-only'],
         'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python'}},
    ]
    identities = {row['id'] for row in expected}
    owners = [row for row in rows
              if row['id'] in identities or '--agent-navigation-only' in row['command']]
    assert owners == expected, 'agent-chat-navigation: expected exactly two distinct focused owners and environments'
    assert not readiness_scripts & {row['command'][1] for row in expected}, \
        'agent-chat-navigation: focused scripts cannot duplicate a readiness owner'
    # Settings already had an ordinary broad owner. Keep it; only the two exact
    # focused invocations are excluded from the preceding frozen inventory.
    assert [row for row in rows if row['id'] == 'settings-drafts'] == [
        {'id': 'settings-drafts', 'command': ['node', prefix + 'settings-drafts-browser.mjs']}], \
        'agent-chat-navigation: retain the existing broad Settings owner'
    return identities


@pytest.mark.parametrize('identity', ['agent-chat-navigation', 'agent-chat-navigation-settings'])
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'identical-duplicate', 'renamed',
                                  'command', 'mode', 'extra-argument', 'wrong-mode',
                                  'environment', 'wrong-python', 'extra-environment',
                                  'readiness', 'legacy-owner'])
def test_agent_navigation_browser_owners_are_distinct_and_additive(identity, fault):
    rows = current_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == identity)
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': identity + '-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/chat-reference-browser.mjs'
    elif fault == 'mode':
        owner['command'].remove('--agent-navigation-only')
    elif fault == 'extra-argument':
        owner['command'].append('--extra')
    elif fault == 'wrong-mode':
        owner['command'][-1] = '--legacy-touch-only'
    elif fault == 'environment':
        owner['env'] = {}
    elif fault == 'wrong-python':
        owner['env']['AMPLIFIER_TEST_PYTHON'] = '/unselected/python'
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'readiness':
        readiness.add(owner['command'][1])
    else:
        rows.remove(next(row for row in rows if row['id'] == 'settings-drafts'))
    with pytest.raises(AssertionError, match='agent-chat-navigation'):
        agent_navigation_browser_additions(rows, readiness, current=True)


def test_agent_navigation_journeys_use_current_host_harness_not_client_or_legacy_view():
    plan = current_plan()
    identities = agent_navigation_browser_additions(plan['scenarios'], set(), current=True)
    host = json.loads((ROOT / 'tests/web/browser-checks.json').read_text())
    assert identities <= {row['id'] for row in host['scenarios']}
    assert identities <= set(host['scenarioOrder'])
    selection = json.loads((ROOT / 'components/web-client.source.json').read_text())
    client = ROOT / (selection['delivery']['path'] if selection['delivery']['type'] == 'directory'
                     else '.build/web-client')
    client_ids = {row['id'] for row in json.loads((client / 'tests/browser-checks.json').read_text())['scenarios']}
    assert not identities & client_ids
    for identity in identities:
        row = next(row for row in plan['scenarios'] if row['id'] == identity)
        assert 'cwd' not in row
        assert (ROOT / row['command'][1]).is_file()
    chat = (ROOT / 'tests/web/chat-library-browser.mjs').read_text()
    settings_fixture = (ROOT / 'tests/web/settings-fixture.mjs').read_text()
    assert "new URL('../../.build/web-client/'" in chat
    assert "new URL('../fixtures/chat_library_server.py'" in chat
    assert "new URL('../fixtures/settings_ui_server.py'" in settings_fixture


def readiness_commands(steps):
    """Each readiness command with the index of its step.

    A step that runs a readiness plan counts as the scripts of that plan, in
    the plan's order: the plan gives each script its own result.
    """
    rows = []
    for index, step in enumerate(steps):
        run = step.get('run', '')
        plan = re.search(r'browser_check_runner\.py --plan (tests/web/readiness[a-z-]*\.json) ', run)
        if plan:
            rows += [(index, coverage_paths('node ' + (Path(row.get('cwd', '.')) / row['command'][1]).as_posix()))
                     for row in json.loads((ROOT / plan[1]).read_text())['scenarios']]
        else:
            rows += [(index, coverage_paths(line.strip())) for line in current_layout_commands(run).splitlines()]
    return rows


def test_source_browser_duplicates_have_one_owner_and_package_overlaps_remain():
    workflows = ROOT / '.github/workflows'
    readiness = yaml.load((workflows / 'public-readiness.yml').read_text(), Loader=yaml.BaseLoader)
    steps = readiness['jobs']['critical']['steps']
    commands = readiness_commands(steps)
    readiness_scripts = {match.group(1) for _, line in commands
                         if (match := re.search(r'node (tests/[^ ]+-browser\.mjs)', line))}
    appearance_lifecycle_browser_addition(current_plan()['scenarios'], readiness_scripts)
    sidebar_responsive_browser_addition(current_plan()['scenarios'], readiness_scripts)
    shared_notices_motion_browser_addition(current_plan()['scenarios'], readiness_scripts)
    attachment_preview_browser_addition(current_plan()['scenarios'], readiness_scripts)
    external_approval_browser_addition(current_plan()['scenarios'], readiness_scripts)
    external_multiparty_browser_addition(current_plan()['scenarios'], readiness_scripts)
    shared_room_browser_addition(current_plan()['scenarios'], readiness_scripts)
    changelog_days_browser_addition(current_plan()['scenarios'], readiness_scripts)
    installation_repair_browser_addition(current_plan()['scenarios'], readiness_scripts)
    layout_pass2_browser_additions(current_plan()['scenarios'], readiness_scripts)
    retained_activity_browser_addition(current_plan()['scenarios'], readiness_scripts)
    context_degradation_browser_addition(current_plan()['scenarios'], readiness_scripts)
    update_configuration_hold_browser_addition(current_plan()['scenarios'], readiness_scripts)
    browser_additions_after_update_configuration_hold(current_plan()['scenarios'], readiness_scripts)
    plan = coverage_plan()
    navigation_ids = agent_navigation_browser_additions(plan['scenarios'], readiness_scripts)
    sidebar_ids = sidebar_controls_browser_addition(plan['scenarios'], readiness_scripts)
    client_addition_ids = input_status_and_action_spacing_browser_additions(plan['scenarios'], readiness_scripts)
    extended_scripts = {row['command'][2 if row['command'][1] == '--test' else 1]
                        for row in plan['scenarios'] if row['id'] not in navigation_ids | sidebar_ids | client_addition_ids}
    source_only = {f'tests/{name}-browser.mjs' for name in (
        'interim-replies', 'draft-reload', 'draft-switch', 'activity-feedback',
        'conversation-navigation', 'workspace-shortcuts', 'inline-media-transition', 'execution-observability',
        'cross-workspace-handoff', 'chat-reference', 'automation-hub', 'settings-drafts', 'approval-layout', 'approval-lifecycle')}
    assert source_only <= extended_scripts
    assert not source_only & readiness_scripts
    installed_overlap = {f'tests/{name}-browser.mjs' for name in (
        'feedback', 'message-outbox', 'canonical-work')}
    assert readiness_scripts & extended_scripts == installed_overlap
    install = next(index for index, line in commands if 'uv pip install' in line and '--reinstall .' in line)
    for script in installed_overlap:
        assert any(index > install and f'node {script}' in line for index, line in commands)
    appearance_preview = 'tests/appearance-preview-navigation-browser.mjs'
    assert appearance_preview in readiness_scripts
    assert appearance_preview not in extended_scripts
    assert sum(f'node {appearance_preview}' in line for _, line in commands) == 1
    # These two existing installed journeys used ../tests/ and frontend/tests/
    # spellings, outside the historical reader's `node tests/` match. Their new
    # paths make them visible here; validate their sole owners before excluding
    # them from the frozen counts below, without inventing two new journeys.
    relocated_readiness = {
        'tests/block-copy-browser.mjs': ('Run each recovery and first-use script on its own',
                                         '--plan tests/web/readiness-checks.json '),
        'tests/inline-media-browser.mjs': ('Check retained inline media in installed package',
                                           'node tests/web/inline-media-browser.mjs'),
    }
    for script, (owner, command) in relocated_readiness.items():
        assert script in readiness_scripts and script not in extended_scripts
        matches = [index for index, line in commands if f'node {script}' in line]
        assert len(matches) == 1, f'{script}: missing or duplicate readiness owner'
        step = steps[matches[0]]
        assert step['name'] == owner
        assert command in current_layout_commands(step['run'])
    block_copy, = [row for row in json.loads((ROOT / 'tests/web/readiness-checks.json').read_text())['scenarios']
                   if row['id'] == 'block-copy']
    assert block_copy['command'] == ['node', 'tests/block-copy-browser.mjs'] and 'cwd' not in block_copy
    # All 108 original scripts, three navigation regressions, confirmed restart,
    # Smart Tool recovery, archive feedback and appearance preview navigation
    # and sequential keyboard reflow, saved MCP recovery, device pairing, and media transition
    # each retain an explicit owning lane; unsaved settings, independent MCP clients
    # and the approval reading-column regression now have owners too. The two
    # recovery additions retain distinct component and full-journey commands;
    # the existing-chat card, adaptive Home, temporary Focus passes and sidebar modes each add a journey.
    # Attachment consumption is one additional source-only owner, not a
    # duplicate readiness invocation or a replacement of any existing script.
    attachment = 'tests/attachment-consumption-browser.mjs'
    assert attachment in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', attachment] for row in plan['scenarios']) == 1
    # Shared Work is also additive: keep the pre-existing union and its single
    # source owner, rather than counting it as an original baseline script.
    shared_work = 'tests/shared-work-browser.mjs'
    assert shared_work in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', shared_work] for row in plan['scenarios']) == 1
    # Destination history adds one source-only journey without replacing an owner.
    history = 'tests/destination-history-browser.mjs'
    assert history in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', history] for row in plan['scenarios']) == 1
    cancellation = 'tests/request-cancellation-browser.mjs'
    assert cancellation in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', cancellation] for row in plan['scenarios']) == 1
    shared_landing = 'tests/shared-landing-browser.mjs'
    assert shared_landing in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', shared_landing] for row in plan['scenarios']) == 1
    tool_details = 'tests/tool-details-browser.mjs'
    assert tool_details in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', tool_details] for row in plan['scenarios']) == 1
    tool_previews = 'tests/tool-previews-browser.mjs'
    assert tool_previews in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', tool_previews] for row in plan['scenarios']) == 1
    attachment_experience = 'tests/attachment-experience-browser.mjs'
    assert attachment_experience in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', attachment_experience] for row in plan['scenarios']) == 1
    pin_reorder = 'tests/pin-rapid-reorder-browser.mjs'
    assert pin_reorder in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', pin_reorder] for row in plan['scenarios']) == 1
    approval = 'tests/approval-lifecycle-browser.mjs'
    assert approval in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', approval] for row in plan['scenarios']) == 1
    dormant = 'tests/dormant-controls-browser.mjs'
    assert dormant in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', dormant] for row in plan['scenarios']) == 1
    # New source journeys are automatic; their manual lanes add installed and
    # negative-control proof without replacing any existing ordinary owner.
    feature_additions = {f'tests/{name}-browser.mjs' for name in
                         ('compact-composer', 'composer-panel-ownership', 'peer-preview', 'peer-preview-header', 'peer-preview-focus',
                          'canvas-chrome', 'canvas-close', 'multi-quote', 'artifact-one-surface', 'delegate-work-stream', 'client-traffic')}
    voice_additions = {f'tests/{name}-browser.mjs' for name in
                       ('chat-scroll-call-boundaries', 'semantic-settings', 'history-refresh', 'voice-work-message')}
    assert voice_additions <= extended_scripts - readiness_scripts
    assert all(sum(row['command'] == ['node', name] for row in plan['scenarios']) == 1
               for name in voice_additions)
    assert feature_additions <= extended_scripts - readiness_scripts
    # Options already has an automatic installed-readiness owner.
    assert 'tests/composer-options-browser.mjs' in readiness_scripts - extended_scripts
    assert sum('node tests/composer-options-browser.mjs' in line for _, line in commands) == 1
    assert all(sum(row['command'] == ['node', name] for row in plan['scenarios']) == 1
               for name in feature_additions)
    # The stream recovery regression adds one background owner. Keep all
    # preceding coverage counts frozen rather than relabeling their baseline.
    state_stream = 'tests/state-stream-browser.mjs'
    assert state_stream in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', state_stream] for row in plan['scenarios']) == 1
    update_delivery = 'tests/update-message-delivery-browser.mjs'
    assert update_delivery in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', update_delivery] for row in plan['scenarios']) == 1
    provider_additions = provider_browser_additions(plan['scenarios'], readiness_scripts)
    fixture_additions = ready_and_question_browser_additions(plan['scenarios'], readiness_scripts)
    canvas_additions = canvas_browser_additions(plan['scenarios'], readiness_scripts)
    context_addition = context_inspector_browser_addition(plan['scenarios'], readiness_scripts)
    immediate_addition = immediate_direction_browser_addition(plan['scenarios'], readiness_scripts)
    waiting_addition = navigation_waiting_browser_addition(plan['scenarios'], readiness_scripts)
    delivery_addition = delivery_warning_browser_addition(plan['scenarios'], readiness_scripts)
    # Subtract only the retired desktop-readiness script from the frozen counts.
    # Validate each new owner before subtracting
    # the additions so missing or duplicated coverage cannot disappear.
    previous_scripts = ((readiness_scripts | extended_scripts) - relocated_readiness.keys() - {state_stream, update_delivery}
                        - provider_additions - fixture_additions - canvas_additions - context_addition - immediate_addition - delivery_addition - waiting_addition)
    assert len(previous_scripts - {attachment, cancellation, shared_landing, tool_details, tool_previews, attachment_experience, pin_reorder, approval, dormant, shared_work} - feature_additions - voice_additions) == 145
    assert len(previous_scripts - {shared_work, 'tests/delegate-work-stream-browser.mjs', 'tests/client-traffic-browser.mjs'} - voice_additions) == 163
    assert len(previous_scripts) == 170
    assert 'tests/update-effects-browser.mjs' in extended_scripts - readiness_scripts
    assert 'tests/adaptive-work-browser.mjs' in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', 'tests/adaptive-work-browser.mjs']
               for row in plan['scenarios']) == 1
    assert 'tests/focus-navigation-browser.mjs' in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', 'tests/focus-navigation-browser.mjs']
               for row in plan['scenarios']) == 1
    assert 'tests/access-mode-browser.mjs' in extended_scripts - readiness_scripts
    assert sum(row['command'] == ['node', 'tests/access-mode-browser.mjs']
               for row in plan['scenarios']) == 1
    assert {'tests/configuration-recovery.test.mjs',
            'tests/configuration-recovery-browser.mjs'} <= extended_scripts - readiness_scripts
    assert 'tests/mcp-recovery-browser.mjs' in extended_scripts - readiness_scripts
    assert 'tests/device-pairing-browser.mjs' in extended_scripts - readiness_scripts

    # Keep coordination's existing direct owner; the extended manifest now also
    # runs this fixed journey exactly once with its own retained evidence folder.
    environment = 'tests/test-environments-browser.mjs'
    assert environment not in readiness_scripts and environment in extended_scripts
    assert sum(row['command'] == ['node', environment] for row in plan['scenarios']) == 1
    owners = []
    for path in workflows.glob('*.yml'):
        value = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for job in value.get('jobs', {}).values():
            for step in job.get('steps', []):
                if f'node {environment}' in coverage_paths(current_layout_commands(step.get('run', ''))):
                    owners.append((path.name, step))
    assert len(owners) == 1 and owners[0][0] == 'coordination.yml'
    assert owners[0][1]['env']['AMPLIFIER_TEST_OUTPUT_DIR'] == '${{ runner.temp }}/test-environments'
    coordination = yaml.load((workflows / 'coordination.yml').read_text(), Loader=yaml.BaseLoader)
    assert environment.replace('tests/', 'tests/web/', 1) in coordination['on']['pull_request']['paths']
    assert any(step.get('if') == 'always()' and step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02'
               and step.get('with', {}).get('path', '').splitlines() == [
                   '${{ runner.temp }}/test-environments',
                   'output/coordination-runtime-readiness.json',
                   'output/mounted-child-boundaries.xml']
               for step in coordination['jobs']['contracts']['steps'])


def test_captured_message_delivery_plan_is_fixed_without_changing_default():
    import copy
    plan = current_plan()
    before = copy.deepcopy(plan)
    focused = runner.captured_message_delivery_plan(plan)
    assert plan == before
    assert focused['scenarios'][0] == {
        'id': 'message-delivery',
        'command': ['node', 'tests/web/message-delivery-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/message-delivery'},
    }
    assert [row['id'] for row in focused['scenarios']] == [
        'message-delivery', 'message-outbox', 'delivery-reconciliation', 'delivery-new-chat']
    assert focused['scenarios'][1:] == [
        next(row for row in plan['scenarios'] if row['id'] == identity)
        for identity in ('message-outbox', 'delivery-reconciliation', 'delivery-new-chat')]
    for mutation in ('missing', 'duplicate', 'command', 'environment', 'cwd'):
        broken = {'schemaVersion': 1, 'scenarios': [copy.deepcopy(next(
            row for row in plan['scenarios'] if row['id'] == 'message-delivery'))]}
        if mutation == 'missing':
            broken['scenarios'] = []
        elif mutation == 'duplicate':
            broken['scenarios'] *= 2
        elif mutation == 'command':
            broken['scenarios'][0]['command'] = ['node', 'tests/other.mjs']
        elif mutation == 'environment':
            broken['scenarios'][0]['env'] = {'UNEXPECTED': 'value'}
        else:
            broken['scenarios'][0]['cwd'] = '.build/web-client'
        with pytest.raises(ValueError):
            runner.captured_message_delivery_plan(broken)


def test_captured_message_delivery_workflow_is_manual_fixed_and_retains_failures():
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    inputs = workflow['on']['workflow_dispatch']['inputs']
    option = inputs['captured_message_delivery']
    assert option['type'] == 'boolean' and option['default'] == 'false'
    assert 'captured_message_delivery' not in workflow['on']['workflow_call']['inputs']
    assert workflow['permissions'] == {'contents': 'read'}
    job = workflow['jobs']['browser']
    steps = job['steps']
    mixed = next(step for step in steps if step.get('name') == 'Reject mixed captured delivery selections')
    for name, value in inputs.items():
        if name != 'captured_message_delivery' and value['type'] == 'boolean':
            assert f'inputs.{name}' in mixed['if']
    assert mixed['run'] == 'exit 1'
    for name, other in workflow['jobs'].items():
        if name != 'browser':
            assert other['steps'][0] == {
                'name': 'Reject mixed captured delivery selection',
                'if': '${{ inputs.captured_message_delivery }}', 'run': 'exit 1'}
    runs = [step for step in steps if 'python scripts/browser_check_runner.py --plan' in step.get('run', '')]
    flag = "${{ inputs.captured_message_delivery && '--captured-message-delivery' || '' }}"
    assert len(runs) == 2 and all(flag in step['run'] for step in runs)
    assert '--budget-seconds 4500' in runs[1]['run']
    full = next(step for step in steps if step.get('name') == 'Run full frontend units for unfiltered nightly/manual coverage')
    assert '!inputs.captured_message_delivery' in full['if']
    for identity in ('captured-host', 'captured-client'):
        step = next(step for step in steps if step.get('id') == identity)
        assert step['if'] == '${{ inputs.captured_message_delivery }}'
        assert step['continue-on-error'] == 'true'
        assert 'tee output/browser-checks/' in step['run'] and 'pipefail' in step['run']
    final = next(step for step in steps if step.get('name') == 'Preserve failed captured delivery contracts')
    assert 'always()' in final['if'] and "steps.captured-host.outcome != 'success'" in final['if']
    assert "steps.captured-client.outcome != 'success'" in final['if'] and final['run'] == 'exit 1'
    assert any(step.get('if') == 'always()' and 'upload-artifact@' in step.get('uses', '') for step in steps)
    source = next(step for step in steps if step.get('name') == 'Bind captured delivery source before setup')
    assert 'HEAD^{tree}' in source['run'] and 'selected-client.json' in source['run']
    initialize = next(i for i, step in enumerate(steps) if '--initialize' in step.get('run', ''))
    install = next(i for i, step in enumerate(steps) if 'uv sync --locked' in step.get('run', ''))
    assert initialize < steps.index(source) < install
    capture = next(step for step in steps if step.get('name') == 'Capture verified captured-delivery build output')
    assert 'mv output/browser-checks "$RUNNER_TEMP/captured-delivery-evidence"' in capture['run']
    assert 'trap ' in capture['run'] and '--destination "$RUNNER_TEMP/captured-frontend-build"' in capture['run']
    assert 'gitignore' not in capture['run'] and 'info/exclude' not in capture['run']


def test_attachment_focus_selects_exact_existing_owner_without_changing_plan():
    import copy
    plan = current_plan()
    before = copy.deepcopy(plan)
    focused = runner.attachment_consumption_plan(plan)
    assert plan == before
    assert focused == {'schemaVersion': 1, 'scenarios': [{
        'id': 'attachment-consumption',
        'command': ['node', 'tests/web/attachment-consumption-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/attachment-consumption'},
    }]}
    for mutation in ('missing', 'duplicate', 'command', 'environment'):
        broken = copy.deepcopy(focused)
        if mutation == 'missing':
            broken['scenarios'] = []
        elif mutation == 'duplicate':
            broken['scenarios'] *= 2
        elif mutation == 'command':
            broken['scenarios'][0]['command'] = ['node', 'tests/other.mjs']
        else:
            broken['scenarios'][0]['env'] = {}
        with pytest.raises(ValueError):
            runner.attachment_consumption_plan(broken)


def test_attachment_focus_workflow_retains_failures_and_default_coverage():
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    assert workflow['on']['workflow_dispatch']['inputs']['attachment_consumption']['default'] == 'false'
    assert 'attachment_consumption' not in workflow['on']['workflow_call']['inputs']
    job = workflow['jobs']['browser']
    assert job['if'] == '${{ !inputs.suggestion_readiness && !inputs.permissions_history && !inputs.readiness_trio && !inputs.canvas_qualification && !inputs.peer_messages && !inputs.mcp_boundary && !inputs.compact_composer && !inputs.destination_history && !inputs.settings_close_diagnostic && !inputs.attachment_experience }}'
    runs = [step for step in job['steps'] if 'python scripts/browser_check_runner.py --plan' in step.get('run', '')]
    assert len(runs) == 2
    flag = "${{ inputs.attachment_consumption && '--attachment-consumption' || '' }}"
    assert all(flag in step['run'] for step in runs)
    assert '--budget-seconds 4500' in runs[1]['run']
    host = next(step for step in job['steps'] if step.get('id') == 'attachment-contracts')
    assert host['if'] == '${{ inputs.attachment_consumption }}' and host['continue-on-error'] == 'true'
    targets = re.findall(r'tests/test_[\w]+\.py', host['run'])
    assert targets == ['tests/test_attachments.py', 'tests/test_message_delivery.py',
                       'tests/test_live_clients.py', 'tests/test_chat_references.py',
                       'tests/test_browser_check_runner.py', 'tests/test_release_qualification.py']
    assert '--junitxml=output/browser-checks/attachment-contracts.xml' in host['run']
    final = next(step for step in job['steps'] if step.get('name') == 'Preserve failed attachment contracts')
    assert final['run'] == 'exit 1'
    assert "always()" in final['if'] and "steps.attachment-contracts.outcome != 'success'" in final['if']
    assert "steps.attachment-client-contracts.outcome != 'success'" in final['if']
    assert any(step.get('if') == 'always()' and step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02'
               for step in job['steps'])


def test_reload_failure_diagnostics_have_retained_scenario_owners():
    rows = {row['id']: row for row in coverage_plan()['scenarios']}
    for identity in ('canonical-work', 'canvas-media'):
        assert rows[identity]['env']['AMPLIFIER_TEST_ARTIFACTS'] == '{root}/output/browser-checks/' + identity
    canvas = (ROOT / 'tests/web/canvas-media-browser.mjs').read_text()
    assert "process.env.AMPLIFIER_TEST_ARTIFACTS" in canvas
    assert "outputDir+'/failure.json'" in canvas
    canonical = (ROOT / 'tests/web/canonical-work-browser.mjs').read_text()
    assert "join(outputDir,'failure-groups.json')" in canonical


def test_performance_reports_are_distinct_and_uploaded():
    rows = coverage_plan()['scenarios']
    reports = {row['id']: row['env']['AMPLIFIER_PERF_EVIDENCE'] for row in rows
               if 'AMPLIFIER_PERF_EVIDENCE' in row.get('env', {})}
    assert len(set(reports.values())) == len(reports), 'A later scenario must not overwrite prior diagnostics'
    assert reports['active-client-performance'] != reports['state-transport']
    # Demand has no performance report writer; it must not borrow another path.
    assert 'demand' not in reports
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    uploads = [step for step in workflow['jobs']['browser']['steps']
               if step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02']
    directories = [line.strip().rstrip('/') + '/' for step in uploads
                   for line in step['with']['path'].splitlines() if line.strip()]
    assert all(any(path.removeprefix('{root}/').startswith(directory) for directory in directories)
               for path in reports.values())


def test_destination_history_manual_route_is_fixed_and_preserves_default_coverage():
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    option = workflow['on']['workflow_dispatch']['inputs']['destination_history']
    assert option['type'] == 'boolean' and option['default'] == 'false'
    assert workflow['permissions'] == {'contents': 'read'}
    assert workflow['jobs']['browser']['if'] == '${{ !inputs.suggestion_readiness && !inputs.permissions_history && !inputs.readiness_trio && !inputs.canvas_qualification && !inputs.peer_messages && !inputs.mcp_boundary && !inputs.compact_composer && !inputs.destination_history && !inputs.settings_close_diagnostic && !inputs.attachment_experience }}'
    focused = workflow['jobs']['destination-history']
    assert focused['if'] == '${{ !inputs.suggestion_readiness && !inputs.permissions_history && !inputs.readiness_trio && !inputs.peer_messages && !inputs.compact_composer && (inputs.destination_history || inputs.settings_close_diagnostic) }}'
    assert workflow['on']['workflow_dispatch']['inputs']['settings_close_diagnostic']['default'] == 'false'
    assert focused['runs-on'] == 'ubuntu-latest' and focused['timeout-minutes'] == '30'
    steps = focused['steps']
    assert not any(step.get('continue-on-error') for step in steps)
    run = '\n'.join(step.get('run', '') for step in steps)
    assert 'secrets.' not in json.dumps(focused)
    assert "wanted = ('destination-history', 'conversation-navigation', 'archive-feedback', 'canvas-dirty', 'draft-switch', 'automation-hub')" in run
    assert "sum(row['id'] == name for row in rows) == 1" in run
    assert 'browser_check_runner.py --plan output/destination-history/plan.json --output output/browser-checks --initialize' in run
    assert '--budget-seconds 1200' in run
    for target in ('test_history_scope.py', 'test_auth.py', 'test_client_navigation.py',
                   'test_approachable_shell.py', 'test_automation_overview.py', 'test_schedules.py',
                   'test_schedule_new_tasks.py'):
        assert f'tests/{target}' in run
    # Standalone policy tests qualify their own wheel in Scheduling package;
    # this app lane exercises the selected delivery through host schedule tests.
    assert 'components/scheduling/tests/test_policy_store.py' not in run
    assert 'tests/test_browser_check_runner.py::test_destination_history_manual_route_is_fixed_and_preserves_default_coverage' in run
    assert 'tests/test_release_qualification.py' not in run
    for target in ('destination-history', 'destination-history-ui', 'api',
                   'conversation-navigation', 'pending-view', 'settings-drafts',
                   'work-shell', 'archive-action', 'archive-feedback', 'attention', 'shell-panels',
                   'automation-hub', 'schedule-editor', 'submission-reset'):
        assert f'tests/{target}.test.mjs' in run
    uploads = [step for step in steps if step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02']
    assert len(uploads) == 1 and uploads[0]['if'] == 'always()'
    assert 'output/destination-history/' in uploads[0]['with']['path']
    assert 'output/browser-checks/' in uploads[0]['with']['path']


def test_attachment_experience_route_is_fixed_and_installs_the_exact_wheel():
    workflow = yaml.load((ROOT / '.github/workflows/browser-checks.yml').read_text(), Loader=yaml.BaseLoader)
    option = workflow['on']['workflow_dispatch']['inputs']['attachment_experience']
    assert option == {'description': 'Fixed attachment modal/drop and consumption checks, source and installed wheel',
                      'type': 'boolean', 'default': 'false'}
    job = workflow['jobs']['attachment-experience']
    assert job['if'] == '${{ !inputs.suggestion_readiness && !inputs.permissions_history && !inputs.readiness_trio && inputs.attachment_experience }}'
    assert job['timeout-minutes'] == '30'
    runs = '\n'.join(step.get('run', '') for step in job['steps'])
    assert "wanted = ('attachment-experience', 'attachment-consumption')" in runs
    assert "intersections = ('pin-retention', 'pin-rapid-reorder', 'conversation-navigation', 'compact-composer', 'peer-preview')" in runs
    assert "assert len(matches) == 1" in runs
    assert 'uv sync --locked --group dev' in runs
    assert 'uv pip install --python .venv/bin/python --no-deps --reinstall output/attachment-experience/wheels/*.whl' in runs
    assert "file.read_bytes() == archive.read(" in runs
    assert 'secrets.' not in json.dumps(job)
    assert all(step.get('if') == 'always()' for step in job['steps']
               if step.get('uses') == 'actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02')
    assert "steps.installed-browser.outcome != 'success'" in json.dumps(job)
    assert "steps.intersections.outcome != 'success'" in json.dumps(job)


def bounded_execute(tmp_path, source, **kwargs):
    return execute(tmp_path, [scenario('pytest', source)], cwd=tmp_path,
                   log_limit=1024, interrupt_grace=.3, **kwargs)


@pytest.mark.parametrize('exit_code', [0, 1])
def test_python_bounded_capture_pass_or_failure_keeps_root_cwd_and_exit(tmp_path, exit_code):
    code, report, output = bounded_execute(tmp_path,
        f'import os;print(os.getcwd(),flush=True);raise SystemExit({exit_code})')
    row, = report['scenarios']
    assert code == exit_code and row['exitCode'] == exit_code
    assert row['status'] == ('passed' if exit_code == 0 else 'failed')
    assert row['reason'] is None and row['cleanup'] == {'remaining': [], 'terminated': 0}
    assert (output / 'pytest.log').read_text().strip() == str(tmp_path)
    assert row['logCapture']['eof'] and not row['logCapture']['truncated']


def test_python_bounded_capture_flood_drains_binary_chunks_without_unbounded_log(tmp_path):
    source = ('import os;os.write(1,b"HEAD"+bytes([255])+b"a"*250000);'
              'os.write(1,b"z"*250000+b"TAIL"+bytes([254]))')
    code, report, output = bounded_execute(tmp_path, source)
    capture = report['scenarios'][0]['logCapture']
    assert code == 0 and capture['bytesObserved'] == 500010
    assert capture['bytesRetained'] == 1024 and capture['truncated'] and capture['eof']
    assert capture['format'] == 'head-tail' and not capture['tailCheckpointMayLag']
    assert (output / 'pytest.log').read_bytes() == b'HEAD\xff' + b'a'*507 + b'z'*507 + b'TAIL\xfe'
    assert not (output / 'pytest.log.tail').exists()


def test_python_log_ring_retains_running_head_and_cursor_then_orders_tail(tmp_path):
    path = tmp_path / 'pytest.log'
    log = runner.BoundedLog(path, 10)
    try:
        log.append(b'0123456789AB')
        evidence = log.receipt()
        assert path.read_bytes() == b'01234'
        assert path.with_suffix('.log.tail').read_bytes() == b'AB789'
        assert evidence['bytesObserved'] == 12 and evidence['tailStart'] == 2
        assert evidence['format'] == 'head-ring-tail' and evidence['tailCheckpointMayLag']
    finally:
        log.close()
    assert path.read_bytes() == b'01234789AB'


@pytest.mark.parametrize('ending', [
    'delayed-eof', 'never-eof', 'overall-deadline', 'case-deadline',
    'cancelled', 'read-error', 'cleanup-unknown', 'late-eof',
])
def test_capture_finalization_observes_pipe_after_leader_exit(tmp_path, monkeypatch, ending):
    """A completed leader/empty census cannot substitute for read-side EOF."""
    from types import SimpleNamespace
    read_fd, write_fd = os.pipe()
    pipe = os.fdopen(read_fd, 'rb', buffering=0)
    clock = SimpleNamespace(now=100.0, sleeps=[], writer_open=True, cleanup=False)
    reads = []
    real_read = os.read
    os.write(write_fd, b'leader done\n')

    def read(fd, size):
        if fd != read_fd:
            return real_read(fd, size)
        assert size <= 65536
        assert len(reads) < 210, 'A busy drain must not avoid clock/deadline checks'
        if ending == 'late-eof' and len(reads) >= 2 and clock.writer_open:
            clock.now = 100.6  # Scheduling/I/O delay within the final drain quantum.
            os.close(write_fd)
            clock.writer_open = False
        if ending == 'read-error' and clock.now >= 100.02:
            raise OSError('synthetic pipe failure')
        try:
            value = real_read(fd, size)
        except BlockingIOError:
            reads.append(('would-block', clock.now))
            raise
        reads.append(('bytes' if value else 'eof', clock.now))
        return value

    def sleep(seconds):
        assert 0 < seconds <= .01
        clock.sleeps.append(seconds)
        clock.now += seconds
        assert clock.now <= 100.51, 'Never-EOF must not consume the whole scenario budget'
        if ending == 'cancelled':
            runner.signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        if ending == 'delayed-eof' and clock.now >= 100.03 and clock.writer_open:
            os.write(write_fd, b'late final bytes\n')
            os.close(write_fd)
            clock.writer_open = False

    class CompletedLeader:
        pid = 12345
        returncode = 0
        stdout = pipe

        def poll(self):
            return 0

        def wait(self, timeout):
            assert clock.cleanup
            assert ending != 'cleanup-unknown', 'Unknown ownership must not wait on the leader'
            return 0

    def cleanup(*args, drain):
        clock.cleanup = True
        drain()  # The real pipe drains available bytes, then reports EAGAIN.
        assert reads[-1][0] == 'would-block' and clock.writer_open
        return {'remaining': ['unknown'] if ending == 'cleanup-unknown' else [], 'terminated': 0}

    monkeypatch.setattr(runner, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(runner.os, 'read', read)
    monkeypatch.setattr(runner, 'process_identities', lambda: {})
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *args, **kwargs: CompletedLeader())
    monkeypatch.setattr(runner, 'retire_group', cleanup)
    budget = .02 if ending == 'overall-deadline' else 100
    case_timeout = .02 if ending == 'case-deadline' else 100
    try:
        code, report, output = execute(tmp_path, [scenario('capture', 'not actually spawned')],
                                       budget=budget, case_timeout=case_timeout, log_limit=1024)
        row, = report['scenarios']
        assert row['exitCode'] == 0
        assert reads[0][0] == 'bytes' and any(kind == 'would-block' for kind, _ in reads)
        if ending == 'delayed-eof':
            assert row['logCapture']['eof'] and reads[-1][0] == 'eof'
            assert (output / 'capture.log').read_bytes() == b'leader done\nlate final bytes\n'
            assert code == 0
            assert row['reason'] is None
        elif ending == 'late-eof':
            assert code == 1 and row['logCapture']['eof']
            assert row['reason'] == 'log_capture_timeout'
            assert row['logCapture']['settlement']['status'] == 'deadline'
            assert not clock.sleeps
        else:
            assert code == 1 and not row['logCapture']['eof']
            assert row['reason'] == {
                'cancelled': 'cancelled', 'read-error': 'log_capture_failed',
            }.get(ending, 'log_incomplete')
        if ending in {'overall-deadline', 'case-deadline'}:
            assert clock.now <= 100.02
        if ending == 'cancelled':
            assert len(clock.sleeps) == 1
        if ending == 'read-error':
            assert row['logCapture']['captureError'] == 'OSError'
            assert len(clock.sleeps) == 2
        if ending == 'never-eof':
            assert .49 <= clock.now - 100 <= .5
        if ending == 'cleanup-unknown':
            assert not clock.sleeps and row['cleanup']['remaining'] == ['unknown']
        assert pipe.closed
    finally:
        if clock.writer_open:
            os.close(write_fd)
        pipe.close()


@pytest.mark.parametrize('ending', ['eof', 'flood', 'cancelled', 'expired', 'write-error'])
def test_capture_settlement_keeps_read_quanta_and_absolute_deadline(tmp_path, monkeypatch, ending):
    from types import SimpleNamespace
    read_fd, write_fd = os.pipe()
    pipe = os.fdopen(read_fd, 'rb', buffering=0)
    capture = runner.BoundedLog(tmp_path / 'capture.log', 128)
    capture.attach(pipe)
    clock = SimpleNamespace(now=100.0, sleeps=0, cancelled=False)
    calls = []
    real_read = os.read

    def read(fd, size):
        if fd != read_fd:
            return real_read(fd, size)
        calls.append(clock.sleeps)
        assert size == 65536 and len(calls) <= 12
        # Every quantum is at most four reads, even with continuous output.
        assert calls.count(clock.sleeps) <= 4
        if ending == 'eof' and len(calls) == 7:
            return b''
        return b'x' * size

    def sleep(seconds):
        assert 0 < seconds <= .01
        clock.now += seconds
        clock.sleeps += 1
        if ending == 'cancelled':
            clock.cancelled = True

    def fail_write(data):
        raise OSError('synthetic disk failure')

    monkeypatch.setattr(runner, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(runner.os, 'read', read)
    if ending == 'write-error':
        monkeypatch.setattr(capture.head, 'write', fail_write)
    try:
        capture.settle(100.0 if ending == 'expired' else 100.02, lambda: clock.cancelled)
        count = len(calls)
        capture.close(drain=False)
        assert len(calls) == count  # No extra read after cancellation/deadline.
        assert clock.now <= 100.02 and clock.sleeps <= 2
        receipt = capture.receipt()
        assert receipt['settlement']['status'] == {
            'eof': 'eof', 'flood': 'deadline', 'cancelled': 'cancelled',
            'expired': 'deadline', 'write-error': 'capture_error',
        }[ending]
        if ending == 'eof':
            assert receipt['eof'] and len(calls) == 7
            assert (tmp_path / 'capture.log').read_bytes() == b'x' * 128
        elif ending == 'expired':
            assert calls == [] and not receipt['eof']
        elif ending == 'cancelled':
            assert len(calls) == 4 and clock.sleeps == 1 and not receipt['eof']
        elif ending == 'write-error':
            assert len(calls) == 4 and clock.sleeps == 0
            assert receipt['captureError'] == 'OSError' and receipt['bytesRetained'] is None
        else:
            assert not receipt['eof'] and receipt['truncated']
    finally:
        if not capture.head.stream.closed:
            capture.close(drain=False)
        os.close(write_fd)
        pipe.close()


def expire_after_progress(monkeypatch, marker):
    # No startup race: the child installs its handler before marking progress.
    original = runner.time.monotonic
    monkeypatch.setattr(runner.time, 'monotonic', lambda: original() + (100 if marker.exists() else 0))


@pytest.mark.parametrize('cancelled', [False, True])
def test_python_progress_then_interruption_preserves_timeout_even_exit_zero(tmp_path, monkeypatch, cancelled):
    ready = tmp_path / 'ready'
    if not cancelled:
        expire_after_progress(monkeypatch, ready)
    source = f'''
import os,signal,time
from pathlib import Path
def finish(*args):
    print("interrupt finalized",flush=True)
    raise SystemExit(0)
signal.signal(signal.SIGINT,finish)
print("test_one PASSED",flush=True)
Path({str(ready)!r}).touch()
{'os.kill(os.getppid(),signal.SIGTERM)' if cancelled else ''}
time.sleep(60)
'''
    code, report, output = bounded_execute(tmp_path, source, budget=10, case_timeout=10)
    row, = report['scenarios']
    assert code == 1 and report['complete'] and not report['passed']
    assert row['reason'] == ('cancelled' if cancelled else 'timeout')
    assert row['exitCode'] == 0 and row['interrupt']['sent']
    assert row['cleanup'] == {'remaining': [], 'terminated': 0}
    assert row['logCapture']['eof']
    assert 'test_one PASSED' in (output / 'pytest.log').read_text()
    assert 'interrupt finalized' in (output / 'pytest.log').read_text()


def test_python_ignored_interrupt_cleans_owned_descendant_not_unrelated(tmp_path, monkeypatch):
    ready = tmp_path / 'ready'
    expire_after_progress(monkeypatch, ready)
    unrelated = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'],
                                  start_new_session=True)
    source = f'''
import os,signal,subprocess,sys,time
from pathlib import Path
signal.signal(signal.SIGINT,signal.SIG_IGN)
p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)
Path({str(ready)!r}).write_text(str(p.pid))
print("before hang",flush=True)
time.sleep(60)
'''
    try:
        code, report, output = bounded_execute(tmp_path, source, budget=10, case_timeout=10)
        row, = report['scenarios']
        assert code == 1 and row['reason'] == 'timeout' and row['interrupt']['sent']
        assert row['cleanup']['remaining'] == [] and row['cleanup']['terminated'] >= 1
        assert unrelated.poll() is None
        child = Path('/proc') / ready.read_text() / 'stat'
        assert not child.exists() or child.read_text().rsplit(')', 1)[1].split()[0] == 'Z'
        assert b'before hang' in (output / 'pytest.log').read_bytes()
    finally:
        unrelated.terminate()
        unrelated.wait(timeout=2)


def test_python_ownership_unreadable_remains_unknown_with_zero_exit(tmp_path, monkeypatch):
    retire = runner.retire_group
    def unavailable(*args, **kwargs):
        assert retire(*args, **kwargs) == {'remaining': [], 'terminated': 0}
        raise PermissionError('Synthetic unavailable ownership after child exit')
    monkeypatch.setattr(runner, 'retire_group', unavailable)
    code, report, _ = bounded_execute(tmp_path, 'print("finished")')
    assert code == 1 and report['scenarios'][0]['exitCode'] == 0
    assert report['scenarios'][0]['cleanup']['remaining'] == ['unknown']


def test_python_interrupt_never_signals_unreadable_or_reused_identity(monkeypatch):
    from types import SimpleNamespace
    calls = []
    monkeypatch.setattr(runner.os, 'pidfd_open', lambda pid: calls.append(pid))
    def unavailable(*args):
        raise PermissionError('No identity evidence')
    monkeypatch.setattr(runner, 'owned_members', unavailable)
    with pytest.raises(PermissionError):
        runner.interrupt_owned(SimpleNamespace(pid=321), 'token', {})
    monkeypatch.setattr(runner, 'owned_members', lambda *args: {})
    assert not runner.interrupt_owned(SimpleNamespace(pid=321), 'token', {})
    assert calls == []


@pytest.mark.parametrize('shape', ['missing', 'malformed', 'oversized', 'entities', 'empty', 'passed', 'failed'])
def test_python_junit_is_bounded_observation_not_an_invented_pass(tmp_path, shape):
    raw, kept = tmp_path / 'junit.pending.xml', tmp_path / 'junit.xml'
    contents = {
        'malformed': b'<testsuite>', 'oversized': b'x'*1025,
        'entities': b'<!DOCTYPE testsuite [<!ENTITY x "value">]><testsuite/>',
        'empty': b'<testsuite tests="0" failures="0" errors="0" skipped="0"/>',
        'passed': b'<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite>',
        'failed': b'<testsuite tests="1" failures="1" errors="0" skipped="0"><testcase name="one"><failure/></testcase></testsuite>',
    }
    if shape != 'missing':
        raw.write_bytes(contents[shape])
    result = runner.junit_evidence(raw, kept, limit=1024)
    expected = {'entities': 'malformed', 'oversized': 'malformed', 'empty': 'parsed',
                'passed': 'parsed', 'failed': 'parsed'}.get(shape, shape)
    assert result['status'] == expected
    if expected != 'parsed':
        assert result['counts'] is None and not kept.exists()
    else:
        assert kept.read_bytes() == contents[shape]
        assert result['counts']['testcases'] == (0 if shape == 'empty' else 1)
        assert result['counts']['failure'] == int(shape == 'failed')


@pytest.mark.parametrize('payload', ['identity', 'diagnostic'])
def test_python_oversized_junit_retains_exact_xml_not_a_count_only_summary(tmp_path, payload):
    # Representative shape, not the unavailable original oversized CI XML.
    # CI's retained log contains a 5.3 MB parameterized name. Diagnostic bodies
    # can independently exceed the retention budget even with short identities.
    large = 'x' * 100_000
    name = large if payload == 'identity' else 'case[param]'
    diagnostic = large if payload == 'diagnostic' else 'original assertion'
    xml = (f'<testsuites><testsuite tests="2" failures="1" errors="2" skipped="1">'
           f'<testcase classname="tests.example" name="{name}"><failure message="failed">'
           f'{diagnostic}</failure><error message="teardown"/></testcase>'
           f'<testcase classname="tests.example" name="{name}"><skipped/><error/>'
           '</testcase></testsuite></testsuites>').encode()
    raw, kept = tmp_path / 'junit.pending.xml', tmp_path / 'junit.xml'
    raw.write_bytes(xml)
    result = runner.junit_evidence(raw, kept, limit=1024)
    assert result['status'] == 'parsed'
    assert result['counts'] == {'testcases': 2, 'failure': 1, 'error': 2, 'skipped': 1}
    compressed = tmp_path / 'junit.xml.gz'
    assert not kept.exists() and compressed.stat().st_size <= 1024
    assert gzip.decompress(compressed.read_bytes()) == raw.read_bytes() == xml
    assert result['file'] == compressed.name and result['encoding'] == 'gzip'
    assert result['contentComplete'] is True
    assert result['sourceBytes'] == len(xml)
    assert result['sourceSha256'] == hashlib.sha256(xml).hexdigest()
    assert result['sha256'] == hashlib.sha256(compressed.read_bytes()).hexdigest()


def test_python_oversized_junit_representative_identity_workload(tmp_path, monkeypatch):
    # This is synthetic, not reconstructed original CI XML. Preserve CI-shaped
    # identities while varying ordinary case count enough to cross the old cap.
    names = ['a' * 5_333_333, '#amp-one{' + '--large:a;' * 100_000]
    cases = [f'<testcase classname="tests.synthetic" name="{name}" time="0.01"/>'
             for name in names]
    cases.extend(f'<testcase classname="tests.synthetic.representative.parameters.module" name="test_case_{i:05d}" time="0.01"/>'
                 for i in range(20_000))
    cases.append('<testcase classname="tests.synthetic" name="failed"><failure message="assertion">'
                 'original diagnostic &amp; traceback</failure></testcase>')
    xml = ('<testsuites><testsuite tests="20003" failures="1" errors="0" skipped="0">'
           + ''.join(cases) + '</testsuite></testsuites>').encode()
    assert len(xml) > runner.PYTHON_JUNIT_BYTES
    raw = tmp_path / 'junit.pending.xml'
    raw.write_bytes(xml)
    read = runner.EvidenceFile.read
    sizes = []
    def bounded(file, size):
        sizes.append(size)
        assert size <= 65536
        return read(file, size)
    monkeypatch.setattr(runner.EvidenceFile, 'read', bounded)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml')
    assert result['status'] == 'parsed' and result['counts']['testcases'] == 20003
    assert result['counts']['failure'] == 1 and sizes
    kept = tmp_path / result['file']
    assert kept.stat().st_size < runner.PYTHON_JUNIT_BYTES
    assert gzip.decompress(kept.read_bytes()) == xml
    print(json.dumps({'syntheticSourceBytes': len(xml), 'retainedBytes': kept.stat().st_size,
                      'readCalls': len(sizes), 'largestRead': max(sizes)}))


@pytest.mark.parametrize('shape,status', [
    ('truncated', 'malformed'), ('trailing', 'malformed'), ('doctype', 'malformed'),
    ('entity', 'malformed'), ('nul', 'malformed'), ('namespace', 'invalid'),
    ('counter', 'invalid'), ('nested', 'invalid'), ('missing-name', 'invalid'),
    ('root-counter', 'invalid'), ('empty-suites', 'invalid'),
])
def test_python_oversized_junit_rejects_invalid_whole_document(tmp_path, shape, status):
    prefix = b'<?xml version="1.0"?>' + b' ' * 65500
    xml = b'<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite></testsuites>'
    if shape == 'truncated':
        xml = xml[:-5]
    elif shape == 'trailing':
        xml += b'garbage'
    elif shape == 'doctype':
        # Split across the parser's 64 KiB reads.
        prefix = b' ' * 65532 + b'<!DOCTYPE testsuites>'
    elif shape == 'entity':
        prefix += b'<!DOCTYPE testsuites [<!ENTITY x SYSTEM "file:///private">]>'
    elif shape == 'nul':
        xml += b'\0'
    elif shape == 'namespace':
        xml = xml.replace(b'<testsuites>', b'<testsuites xmlns="private">')
    elif shape == 'counter':
        # Fewer declared tests than entries. More is what pytest writes for subtests.
        xml = xml.replace(b'tests="1"', b'tests="0"')
    elif shape == 'nested':
        xml = xml.replace(b'<testcase name="one"/>', b'<system-out><testcase name="one"/></system-out>')
    elif shape == 'missing-name':
        xml = xml.replace(b' name="one"', b'')
    elif shape == 'root-counter':
        xml = xml.replace(b'<testsuites>', b'<testsuites tests="2">')
    elif shape == 'empty-suites':
        xml = b'<testsuites/>'
    raw = tmp_path / 'junit.pending.xml'
    raw.write_bytes(prefix + xml)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == status and result['counts'] is None
    assert not list(tmp_path.glob('junit.xml*')) and not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('bound', ['scan', 'token', 'compressed', 'time'])
def test_python_oversized_junit_limits_do_not_publish_partial_counts(tmp_path, monkeypatch, bound):
    raw = tmp_path / 'junit.pending.xml'
    text = 'x' * 200_000
    if bound == 'compressed':
        text = ''.join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(3000))
    xml = ('<testsuite tests="1" failures="0" errors="0" skipped="0">'
           '<testcase name="one"><system-out>' + text + '</system-out></testcase></testsuite>')
    raw.write_text(xml)
    if bound == 'scan':
        monkeypatch.setattr(runner, 'PYTHON_JUNIT_SCAN_BYTES', 2000)
    elif bound == 'token':
        raw.write_text('<testsuite name="' + 'x' * 200_000)
        monkeypatch.setattr(runner, 'PYTHON_JUNIT_BYTES', 65536)
    elif bound == 'time':
        monkeypatch.setattr(runner, 'PYTHON_JUNIT_SCAN_SECONDS', 0)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == 'oversized' and result['counts'] is None
    assert result['reason'] == {'scan': 'scan_limit', 'token': 'token_limit',
                                'compressed': 'compressed_limit', 'time': 'scan_timeout'}[bound]
    assert not list(tmp_path.glob('junit.xml*')) and not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('shape', ['symlink', 'dangling', 'hardlink', 'fifo'])
def test_python_oversized_junit_uses_secure_atomic_retention(tmp_path, shape):
    raw = tmp_path / 'junit.pending.xml'
    raw.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0">'
                   '<testcase name="one"><system-out>' + 'x' * 100_000 +
                   '</system-out></testcase></testsuite>')
    outside = tmp_path / 'outside'
    outside.write_text('untouched')
    plant_evidence_entry(tmp_path / 'junit.xml.gz', shape, outside)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == 'retention_failed' and result['counts'] is None
    assert outside.read_text() == 'untouched' and not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('mutation', ['replace', 'grow', 'disk-error'])
def test_python_oversized_junit_source_and_retention_faults(tmp_path, monkeypatch, mutation):
    raw = tmp_path / 'junit.pending.xml'
    raw.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0">'
                   '<testcase name="one"><system-out>' + 'x' * 100_000 +
                   '</system-out></testcase></testsuite>')
    original = runner.EvidenceFile.read
    changed = False
    def read(file, size):
        nonlocal changed
        data = original(file, size)
        if not changed and mutation != 'disk-error':
            changed = True
            if mutation == 'replace':
                raw.unlink()
                raw.write_text('replacement')
            else:
                # Same size, different timestamp: valid bytes are not sufficient.
                os.utime(raw, ns=(1, 1))
        return data
    monkeypatch.setattr(runner.EvidenceFile, 'read', read)
    if mutation == 'disk-error':
        def fail(*args):
            raise OSError('ENOSPC')
        monkeypatch.setattr(runner.EvidenceFile, 'write', fail)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == ('retention_failed' if mutation == 'disk-error' else 'unreadable')
    assert result['counts'] is None and not list(tmp_path.glob('junit.xml*'))
    assert not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('exit_code,reason,complete', [(0, None, True), (1, None, True),
                                                       (2, None, False), (0, 'timeout', False)])
def test_python_compressed_junit_does_not_change_execution_verdict(tmp_path, monkeypatch, exit_code, reason, complete):
    raw = tmp_path / 'junit.pending.xml'
    raw.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0">'
                   '<testcase name="one"><system-out>' + 'x' * 100_000 +
                   '</system-out></testcase></testsuite>')
    original = runner.junit_evidence
    monkeypatch.setattr(runner, 'junit_evidence', lambda *args, **kw: original(*args, limit=1024, **kw))
    report = {'complete': True, 'scenarios': [{'status': 'passed' if exit_code == 0 else 'failed',
              'exitCode': exit_code, 'reason': reason, 'cleanup': {'remaining': [], 'terminated': 0}}]}
    assert runner.finish_python_report(tmp_path, report) == (0 if exit_code == 0 and not reason else 1)
    assert report['pytestSessionComplete'] is complete
    assert report['junit']['status'] == 'parsed' and report['junit']['encoding'] == 'gzip'
    first = (tmp_path / 'junit.xml.gz').read_bytes()
    runner.finish_python_report(tmp_path, report)
    assert (tmp_path / 'junit.xml.gz').read_bytes() == first


def test_python_compressed_junit_is_stale_evidence_and_cannot_be_reset(tmp_path):
    (tmp_path / 'junit.xml.gz').write_bytes(b'old')
    with pytest.raises(ValueError, match='already exists'):
        runner.python_suite(tmp_path, tmp_path, {}, runner.time.monotonic() + 10, initialize=True)
    assert (tmp_path / 'junit.xml.gz').read_bytes() == b'old'


@pytest.mark.parametrize('padding', [0, 100_000])
def test_python_junit_unknown_encoding_saves_nonpassing_receipt(tmp_path, monkeypatch, padding):
    (tmp_path / 'junit.pending.xml').write_bytes(
        b'<?xml version="1.0" encoding="not-an-encoding"?>' + b' ' * padding +
        b'<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite>')
    original = runner.junit_evidence
    monkeypatch.setattr(runner, 'junit_evidence', lambda *a, **kw: original(*a, limit=1024, **kw))
    report = {'complete': True, 'scenarios': [{'status': 'passed', 'exitCode': 0, 'reason': None,
              'cleanup': {'remaining': [], 'terminated': 0}}]}
    assert runner.finish_python_report(tmp_path, report) == 1
    saved = runner.read_python_report(tmp_path)
    assert saved['junit'] == {'status': 'malformed', 'counts': None}
    assert saved['pytestSessionComplete'] and not saved['passed']
    assert not list(tmp_path.glob('junit.xml*'))


@pytest.mark.parametrize('compressed', [False, True])
def test_python_junit_refuses_conflicting_retained_representation(tmp_path, compressed):
    raw = tmp_path / 'junit.pending.xml'
    raw.write_text('<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one">'
                   '<system-out>' + 'x' * (100_000 if compressed else 0) +
                   '</system-out></testcase></testsuite>')
    previous = tmp_path / ('junit.xml' if compressed else 'junit.xml.gz')
    previous.write_bytes(b'prior exact evidence')
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == 'retention_failed' and result['counts'] is None
    assert previous.read_bytes() == b'prior exact evidence'
    assert len(list(tmp_path.glob('junit.xml*'))) == 1


@pytest.mark.parametrize('excess', [0, 1])
def test_python_junit_scan_limit_exact_boundary(tmp_path, monkeypatch, excess):
    raw = tmp_path / 'junit.pending.xml'
    xml = (b'<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one">'
           b'<system-out>' + b'x' * 100_000 + b'</system-out></testcase></testsuite>')
    raw.write_bytes(xml)
    monkeypatch.setattr(runner, 'PYTHON_JUNIT_SCAN_BYTES', len(xml) - excess)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == ('oversized' if excess else 'parsed')
    assert (tmp_path / 'junit.xml.gz').exists() is (not excess)


@pytest.mark.parametrize('token', ['<!--', '<?long ', '<testsuite name="'])
def test_python_junit_unfinished_tokens_are_bounded(tmp_path, monkeypatch, token):
    (tmp_path / 'junit.pending.xml').write_text(token + 'x' * 200_000)
    monkeypatch.setattr(runner, 'PYTHON_JUNIT_BYTES', 65536)
    result = runner.junit_evidence(tmp_path / 'junit.pending.xml', tmp_path / 'junit.xml', limit=1024)
    assert result['status'] == 'oversized' and result['reason'] == 'token_limit'
    assert result['counts'] is None and not list(tmp_path.glob('junit.xml*'))


def test_python_tiny_real_pytest_oversized_emission_keeps_failure_and_identities(tmp_path):
    tests = tmp_path / 'test_emission.py'
    tests.write_text('''import pytest
@pytest.mark.parametrize("value", [1, 2], ids=["a"*5333333, "b"*1000000])
def test_large_identity(value):
    assert value
def test_failure():
    raise AssertionError("diagnostic-"*250000)
''')
    output = tmp_path / 'results'
    row = {'id': 'pytest', 'command': [sys.executable, '-u', '-m', 'pytest', '-q', '--tb=short',
           '-c', '/dev/null', str(tests), '--junitxml=output/python-checks/junit.pending.xml'],
           'env': {'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}}
    code, report, _ = execute(tmp_path, [row], budget=30, case_timeout=30, cwd=tmp_path,
                             log_limit=16384, junit_output=output / 'junit.pending.xml')
    raw = (output / 'junit.pending.xml').read_bytes()
    assert len(raw) > runner.PYTHON_JUNIT_BYTES
    assert code == 1 and runner.finish_python_report(output, report) == 1
    assert report['scenarios'][0]['exitCode'] == 1 and report['pytestSessionComplete']
    assert report['scenarios'][0]['cleanup'] == {'remaining': [], 'terminated': 0}
    assert not report['passed'] and report['junit']['status'] == 'parsed'
    assert report['junit']['counts'] == {'testcases': 3, 'failure': 1, 'error': 0, 'skipped': 0}
    assert gzip.decompress((output / 'junit.xml.gz').read_bytes()) == raw
    tree = runner.ET.fromstring(raw)
    names = [case.get('name') for case in tree.iter('testcase')]
    assert names == ['test_large_identity[' + 'a'*5333333 + ']',
                     'test_large_identity[' + 'b'*1000000 + ']', 'test_failure']
    assert 'diagnostic-' in tree.find('.//failure').text


@pytest.mark.parametrize('shape', ['missing', 'malformed', 'oversized', 'empty'])
def test_python_exit_zero_cannot_invent_junit_success(tmp_path, monkeypatch, shape):
    monkeypatch.setattr(runner, 'junit_evidence', lambda *args, **kwargs: {
        'status': 'parsed' if shape == 'empty' else shape,
        'counts': {'testcases': 0, 'failure': 0, 'error': 0} if shape == 'empty' else None})
    report = {'passed': True, 'complete': True, 'scenarios': [
        {'status': 'passed', 'exitCode': 0, 'reason': None, 'cleanup': {'remaining': [], 'terminated': 0}}]}
    assert runner.finish_python_report(tmp_path, report) == 1
    assert report['pytestSessionComplete'] and not report['passed']


def test_python_early_preparation_budget_exhaustion_never_launches(tmp_path, monkeypatch):
    output = tmp_path / 'output'
    provenance = {'revision': 'a'*40}
    deadline = runner.time.monotonic() + 10
    assert runner.python_suite(tmp_path, output, provenance, deadline, initialize=True) == 0
    monkeypatch.setattr(runner.time, 'monotonic', lambda: deadline + 1)
    def forbidden(*args, **kwargs):
        pytest.fail('Preparation consumed the original budget; no pytest launch')
    monkeypatch.setattr(runner.subprocess, 'Popen', forbidden)
    assert runner.python_suite(tmp_path, output, provenance, deadline) == 1
    report = json.loads((output / 'results.json').read_text())
    assert report['scenarios'][0]['status'] == 'unrun'
    assert report['scenarios'][0]['reason'] == 'budget_exhausted_before_pytest'
    assert report['pytestSessionStatus'] == 'not_started'
    assert not report['complete'] and not report['pytestSessionComplete'] and not report['passed']
    assert report['junit'] == {'status': 'missing', 'counts': None}
    with pytest.raises(ValueError, match='no replay'):
        # A future deadline must not be used to replay a settled preflight.
        runner.python_suite(tmp_path, output, provenance, deadline)


@pytest.mark.parametrize('state', ['unrun', 'running'])
def test_python_finalize_preparation_failure_or_lost_runner_without_replay(tmp_path, monkeypatch, state):
    output = tmp_path / 'output'
    deadline = runner.time.monotonic() + 60
    runner.python_suite(tmp_path, output, {}, deadline, initialize=True)
    report = json.loads((output / 'results.json').read_text())
    report['scenarios'][0]['status'] = state
    runner.save(output, report)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **k: pytest.fail('Finalize cannot execute'))
    assert runner.python_suite(tmp_path, output, {}, deadline, finalize=True) == 1
    report = json.loads((output / 'results.json').read_text())
    assert report['scenarios'][0]['reason'] == ('preparation_not_completed' if state == 'unrun' else 'execution_outcome_unknown')
    assert not report['pytestSessionComplete'] and not report['passed']
    if state == 'running':
        assert report['scenarios'][0]['cleanup']['remaining'] == ['unknown']


def test_python_full_mode_requires_original_source_deadline_and_no_replay(tmp_path, monkeypatch):
    output = tmp_path / 'output'
    deadline = runner.time.monotonic() + 60
    runner.python_suite(tmp_path, output, {'revision': 'original'}, deadline, initialize=True)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **k: pytest.fail('No execution in refusal controls'))
    with pytest.raises(ValueError, match='already exists'):
        runner.python_suite(tmp_path, output, {'revision': 'original'}, deadline, initialize=True)
    for source, changed_deadline in [({'revision': 'other'}, deadline), ({'revision': 'original'}, deadline + 1)]:
        with pytest.raises(ValueError, match='changed'):
            runner.python_suite(tmp_path, output, source, changed_deadline)


@pytest.mark.parametrize('exit_code', [0, 1])
def test_python_profile_keeps_initial_deadline_and_independent_completion_fields(tmp_path, monkeypatch, exit_code):
    output = tmp_path / 'output'
    deadline = runner.time.monotonic() + 10
    xml = f'<testsuite tests="1" failures="{exit_code}" errors="0" skipped="0"><testcase name="one">' + ('<failure/>' if exit_code else '') + '</testcase></testsuite>'
    command = [sys.executable, '-c', 'import sys;from pathlib import Path;'
               f'Path(sys.argv[1].split("=",1)[1]).write_text({xml!r});'
               f'print("one test finished",flush=True);raise SystemExit({exit_code})',
               '--junitxml=output/python-checks/junit.pending.xml']
    monkeypatch.setattr(runner, 'PYTHON_COMMAND', command)
    save = runner.save
    checkpoints = []
    def record(folder, report):
        checkpoints.append(json.loads(json.dumps(report)))
        save(folder, report)
    monkeypatch.setattr(runner, 'save', record)
    runner.python_suite(tmp_path, output, {}, deadline, initialize=True)
    assert runner.python_suite(tmp_path, output, {}, deadline) == exit_code
    report = json.loads((output / 'results.json').read_text())
    assert report['deadlineMonotonic'] == deadline
    assert report['complete'] and report['pytestSessionComplete']
    assert report['pytestSessionStatus'] == 'completed'
    assert report['scenarioListComplete']
    assert report['passed'] is (exit_code == 0)
    assert report['junit']['counts'] == {'testcases': 1, 'failure': exit_code, 'error': 0, 'skipped': 0}
    assert report['scenarios'][0]['command'] == command
    assert report['scenarios'][0]['executedCommand'][-1].startswith('--junitxml=/proc/self/fd/')
    assert report['scenarios'][0]['junitFileIdentity'] == [
        (output / 'junit.pending.xml').stat().st_dev, (output / 'junit.pending.xml').stat().st_ino]
    assert all(not r['passed'] for r in checkpoints if r['junit']['status'] == 'not_started')
    assert runner.python_suite(tmp_path, output, {}, deadline, finalize=True) == exit_code
    with pytest.raises(ValueError, match='no replay'):
        runner.python_suite(tmp_path, output, {}, deadline)


@pytest.mark.parametrize('name', ['pytest.log', 'pytest.log.tail', 'junit.pending.xml', 'junit.xml'])
def test_python_initialize_refuses_stale_output_without_receipt(tmp_path, name):
    (tmp_path / name).write_text('retained old evidence')
    with pytest.raises(ValueError, match='already exists'):
        runner.python_suite(tmp_path, tmp_path, {}, runner.time.monotonic() + 10, initialize=True)
    assert (tmp_path / name).read_text() == 'retained old evidence'
    assert not (tmp_path / 'results.json').exists()


def test_python_tiny_real_pytest_interrupt_retains_partial_xml_not_session_completion(tmp_path, monkeypatch):
    ready = tmp_path / 'ready'
    expire_after_progress(monkeypatch, ready)
    tests = tmp_path / 'test_tiny.py'
    tests.write_text(f'''from pathlib import Path
import time
def test_first():
    assert True
def test_hangs():
    Path({str(ready)!r}).touch()
    time.sleep(60)
''')
    output = tmp_path / 'results'
    row = {'id': 'pytest', 'command': [sys.executable, '-u', '-m', 'pytest', '-v', '--tb=short',
           '-c', '/dev/null', str(tests), '--junitxml=output/python-checks/junit.pending.xml'],
           'env': {'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}}
    code, report, output = execute(tmp_path, [row], budget=30, case_timeout=30,
                                  cwd=tmp_path, log_limit=16384, interrupt_grace=3,
                                  junit_output=output / 'junit.pending.xml')
    assert code == 1 and report['complete'] and report['scenarios'][0]['reason'] == 'timeout'
    assert runner.finish_python_report(output, report) == 1
    assert not report['pytestSessionComplete'] and not report['passed']
    # Pytest may retain the interrupted setup-only reporter without a name/count.
    # Keep that bounded XML, but never turn partial coverage into invented counts.
    assert report['junit']['status'] in {'parsed', 'invalid'}
    if report['junit']['status'] == 'parsed':
        assert report['junit']['counts']['testcases'] >= 1
    else:
        assert report['junit']['reason'] in {'case_identity_missing', 'counter_mismatch'}
        assert report['junit']['counts'] is None
    assert report['pytestSessionStatus'] == 'incomplete'
    assert b'test_first PASSED' in (output / 'pytest.log').read_bytes()


def plant_evidence_entry(path, shape, outside):
    if shape == 'symlink':
        path.symlink_to(outside)
    elif shape == 'dangling':
        path.symlink_to(outside.with_name('missing-target'))
    elif shape == 'hardlink':
        os.link(outside, path)
    else:
        assert shape == 'fifo'
        os.mkfifo(path)


@pytest.mark.parametrize('shape', ['symlink', 'dangling', 'hardlink', 'fifo'])
@pytest.mark.parametrize('reader', ['junit', 'results'])
def test_python_evidence_reads_refuse_special_entries_without_blocking(tmp_path, shape, reader):
    output = tmp_path / 'evidence'
    output.mkdir()
    outside = tmp_path / 'outside'
    outside.write_bytes(b'private bytes never read')
    name = 'junit.pending.xml' if reader == 'junit' else 'results.json'
    plant_evidence_entry(output / name, shape, outside)
    if reader == 'junit':
        result = runner.junit_evidence(output / name, output / 'junit.xml')
        assert result['status'] == 'unreadable' and result['counts'] is None
    else:
        with pytest.raises(OSError):
            runner.read_python_report(output)
    assert outside.read_bytes() == b'private bytes never read'
    assert not (tmp_path / 'missing-target').exists()


@pytest.mark.parametrize('shape', ['symlink', 'dangling', 'hardlink', 'fifo'])
@pytest.mark.parametrize('writer', ['results', 'junit', 'head', 'tail'])
def test_python_evidence_writers_never_clobber_external_or_special_entries(tmp_path, shape, writer):
    output = tmp_path / 'evidence'
    output.mkdir()
    outside = tmp_path / 'outside'
    outside.write_bytes(b'untouched external bytes')
    name = {'results': 'results.json', 'junit': 'junit.xml', 'head': 'pytest.log', 'tail': 'pytest.log.tail'}[writer]
    plant_evidence_entry(output / name, shape, outside)
    if writer == 'results':
        with pytest.raises(OSError):
            runner.save(output, {'passed': False})
    elif writer == 'junit':
        (output / 'junit.pending.xml').write_bytes(b'<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite>')
        result = runner.junit_evidence(output / 'junit.pending.xml', output / name)
        assert result['status'] == 'retention_failed' and result['counts'] is None
    else:
        with pytest.raises(OSError):
            runner.BoundedLog(output / 'pytest.log', 1024)
    assert outside.read_bytes() == b'untouched external bytes'
    assert not (tmp_path / 'missing-target').exists()
    assert not list(output.glob('.*.tmp'))


@pytest.mark.parametrize('shape', ['symlink', 'dangling', 'hardlink', 'fifo'])
def test_python_report_does_not_use_predictable_temporary_entry(tmp_path, shape):
    outside = tmp_path / 'outside'
    outside.write_bytes(b'retained')
    output = tmp_path / 'evidence'
    output.mkdir()
    plant_evidence_entry(output / 'results.tmp', shape, outside)
    runner.save(output, {'passed': False})
    assert json.loads((output / 'results.json').read_text()) == {'passed': False}
    assert outside.read_bytes() == b'retained'
    assert not (tmp_path / 'missing-target').exists()
    assert not list(output.glob('.*.tmp'))


@pytest.mark.parametrize('shape', ['symlink', 'hardlink'])
def test_python_report_rechecks_destination_before_atomic_publish(tmp_path, monkeypatch, shape):
    output = tmp_path / 'evidence'
    output.mkdir()
    outside = tmp_path / 'outside'
    outside.write_bytes(b'retained')
    runner.save(output, {'passed': False})
    original = runner.EvidenceFile.write
    def replace_after_open(file, data):
        size = original(file, data)
        (output / 'results.json').unlink()
        plant_evidence_entry(output / 'results.json', shape, outside)
        return size
    monkeypatch.setattr(runner.EvidenceFile, 'write', replace_after_open)
    with pytest.raises(OSError):
        runner.save(output, {'passed': True})
    assert outside.read_bytes() == b'retained'
    assert not list(output.glob('.*.tmp'))


def test_python_evidence_read_rechecks_identity_after_open(tmp_path, monkeypatch):
    raw = tmp_path / 'junit.pending.xml'
    raw.write_bytes(b'<testsuite tests="0" failures="0" errors="0" skipped="0"/>')
    outside = tmp_path / 'outside'
    outside.write_bytes(b'untouched')
    read = runner.EvidenceFile.read
    def replace_after_read(file, size):
        data = read(file, size)
        raw.unlink()
        raw.symlink_to(outside)
        return data
    monkeypatch.setattr(runner.EvidenceFile, 'read', replace_after_read)
    result = runner.junit_evidence(raw, tmp_path / 'junit.xml')
    assert result['status'] == 'unreadable' and result['counts'] is None
    assert outside.read_bytes() == b'untouched'
    assert not (tmp_path / 'junit.xml').exists()


def test_python_atomic_publication_refuses_exclusive_temp_collision(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(runner.uuid, 'uuid4', lambda: SimpleNamespace(hex='collision'))
    outside = tmp_path / 'outside'
    outside.write_bytes(b'untouched')
    (tmp_path / '.results.json.collision.tmp').symlink_to(outside)
    with pytest.raises(OSError):
        runner.save(tmp_path, {'passed': False})
    assert outside.read_bytes() == b'untouched'
    assert not (tmp_path / 'results.json').exists()


@pytest.mark.parametrize('name', ['results.json', 'pytest.log', 'pytest.log.tail', 'junit.pending.xml', 'junit.xml'])
def test_python_initialize_rejects_dangling_evidence(tmp_path, name):
    (tmp_path / name).symlink_to(tmp_path / 'missing')
    with pytest.raises(ValueError, match='already exists'):
        runner.python_suite(tmp_path, tmp_path, {}, runner.time.monotonic() + 10, initialize=True)
    assert not (tmp_path / 'missing').exists()


@pytest.mark.parametrize('name', ['results.json', 'pytest.log', 'pytest.log.tail', 'junit.pending.xml'])
@pytest.mark.parametrize('shape', ['symlink', 'hardlink', 'fifo'])
def test_python_replacement_after_initialization_refuses_before_launch(tmp_path, monkeypatch, name, shape):
    output = tmp_path / 'evidence'
    deadline = runner.time.monotonic() + 10
    runner.python_suite(tmp_path, output, {}, deadline, initialize=True)
    outside = tmp_path / 'outside'
    outside.write_bytes(b'do not overwrite')
    path = output / name
    if path.exists():
        path.unlink()
    plant_evidence_entry(path, shape, outside)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **k: pytest.fail('Unsafe evidence must not launch pytest'))
    if name == 'results.json':
        with pytest.raises(OSError):
            runner.python_suite(tmp_path, output, {}, deadline)
    else:
        assert runner.python_suite(tmp_path, output, {}, deadline) == 1
        assert not runner.read_python_report(output)['passed']
    assert outside.read_bytes() == b'do not overwrite'


def test_python_evidence_directory_symlink_cannot_redirect_creation(tmp_path):
    outside = tmp_path / 'outside'
    outside.mkdir()
    (tmp_path / 'redirect').symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        runner.python_suite(tmp_path, tmp_path / 'redirect' / 'new', {},
                            runner.time.monotonic() + 10, initialize=True)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize('entry', ['pytest.log', 'pytest.log.tail'])
def test_python_open_log_identity_replacement_is_capture_failure_not_external_write(tmp_path, entry):
    outside = tmp_path / 'outside'
    outside.write_bytes(b'retained')
    output = tmp_path / 'evidence'
    output.mkdir()
    log = runner.BoundedLog(output / 'pytest.log', 10)
    try:
        (output / entry).unlink()
        (output / entry).symlink_to(outside)
        with pytest.raises(OSError):
            log.append(b'0123456789')
        log.append(b'discarded now')
        assert log.receipt()['captureError']
        assert log.receipt()['bytesRetained'] is None
    finally:
        log.close()
    assert outside.read_bytes() == b'retained'


def test_python_junit_expected_writer_identity_cannot_be_replaced(tmp_path):
    raw = tmp_path / 'junit.pending.xml'
    owned = runner.EvidenceFile(raw, create=True)
    expected = list(owned.identity)
    try:
        raw.unlink()
        raw.write_bytes(b'<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="other"/></testsuite>')
        result = runner.junit_evidence(raw, tmp_path / 'junit.xml', expected=expected)
        assert result['status'] == 'unreadable' and result['counts'] is None
        assert not (tmp_path / 'junit.xml').exists()
    finally:
        owned.close()


def test_python_junit_child_uses_owned_fd_after_path_replacement(tmp_path, monkeypatch):
    output = tmp_path / 'evidence'
    raw = output / 'junit.pending.xml'
    outside = tmp_path / 'outside'
    outside.write_bytes(b'external bytes')
    xml = '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite>'
    source = ('import sys;from pathlib import Path;'
              f'p=Path({str(raw)!r});p.unlink();p.symlink_to({str(outside)!r});'
              f'Path(sys.argv[1].split("=",1)[1]).write_text({xml!r})')
    monkeypatch.setattr(runner, 'PYTHON_COMMAND', [sys.executable, '-c', source,
        '--junitxml=output/python-checks/junit.pending.xml'])
    deadline = runner.time.monotonic() + 10
    runner.python_suite(tmp_path, output, {}, deadline, initialize=True)
    assert runner.python_suite(tmp_path, output, {}, deadline) == 1
    report = runner.read_python_report(output)
    assert report['scenarios'][0]['exitCode'] == 0
    assert report['scenarios'][0]['reason'] == 'junit_identity_changed'
    assert report['junit']['status'] == 'unreadable' and report['junit']['counts'] is None
    assert outside.read_bytes() == b'external bytes'


@pytest.mark.parametrize('child_exits', [False, True])
def test_python_capture_disk_error_still_drains_and_retires_owned_child(tmp_path, monkeypatch, child_exits):
    pid = tmp_path / 'owned.pid'
    write = runner.EvidenceFile.write
    failed = []
    def disk_full(file, data):
        if file.name == 'pytest.log':
            failed.append(True)
            raise OSError('Synthetic ENOSPC')
        return write(file, data)
    monkeypatch.setattr(runner.EvidenceFile, 'write', disk_full)
    source = f'''
import os,signal,time
from pathlib import Path
signal.signal(signal.SIGINT,signal.SIG_IGN)
Path({str(pid)!r}).write_text(str(os.getpid()))
os.write(1,b"progress")
{'raise SystemExit(0)' if child_exits else 'while True: os.write(1,b"x"*65536)'}
'''
    code, report, _ = bounded_execute(tmp_path, source, budget=5, case_timeout=5)
    row, = report['scenarios']
    assert code == 1 and row['status'] == 'failed'
    assert row['reason'] == 'log_capture_failed'
    assert row['logError'] == 'OSError' and row['logCapture']['captureError'] == 'OSError'
    assert row['logCapture']['bytesRetained'] is None and len(failed) == 1
    assert row['cleanup']['remaining'] == []
    if child_exits:
        assert row['exitCode'] == 0
    child = Path('/proc') / pid.read_text() / 'stat'
    assert not child.exists() or child.read_text().rsplit(')', 1)[1].split()[0] == 'Z'


def test_python_cleanup_drain_error_does_not_skip_available_identity_inspection(monkeypatch):
    inspections = []
    monkeypatch.setattr(runner, 'owned_members', lambda *args, **kwargs: inspections.append(True) or {})
    def failed_drain():
        raise OSError('Capture failed')
    cleanup = runner.retire_group(-1, 'synthetic', drain=failed_drain)
    assert inspections
    assert cleanup == {'remaining': [], 'terminated': 0, 'drainError': 'OSError'}


@pytest.mark.parametrize('xml', [
    '<testsuite tests="2" failures="1" errors="0" skipped="0"><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="0" errors="1" skipped="0"><testcase name="one"/></testsuite>',
    '<testsuite tests="-1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="-1" errors="0" skipped="0"><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="nan" errors="0" skipped="0"><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="0" errors="0"><testcase name="one"/></testsuite>',
    '<testsuite><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase/></testsuite>',
    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"><failure/></testcase></testsuite>',
    '<testsuite tests="1" failures="0" errors="0" skipped="1"><testcase name="one"/></testsuite>',
    '<testsuite tests="1" failures="0" errors="0" skipped="0"><wrapper><testcase name="one"/></wrapper></testsuite>',
    '<testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"><testcase name="nested"/></testcase></testsuite>',
    '<testsuites tests="2"><testsuite tests="1" failures="0" errors="0" skipped="0"><testcase name="one"/></testsuite></testsuites>',
    '<testsuites><testsuites/></testsuites>',
])
def test_python_exit_zero_with_contradictory_junit_cannot_pass(tmp_path, xml):
    (tmp_path / 'junit.pending.xml').write_text(xml)
    report = {'passed': True, 'complete': True, 'scenarios': [
        {'status': 'passed', 'exitCode': 0, 'reason': None, 'cleanup': {'remaining': [], 'terminated': 0}}]}
    assert runner.finish_python_report(tmp_path, report) == 1
    assert report['junit']['status'] == 'invalid' and report['junit']['counts'] is None
    assert report['pytestSessionComplete'] and not report['passed']
    assert (tmp_path / 'junit.xml').read_text() == xml


@pytest.mark.parametrize('outcomes,counts,exit_code', [
    ('', {'testcases': 1, 'failure': 0, 'error': 0, 'skipped': 0}, 0),
    ('<skipped type="pytest.skip"/>', {'testcases': 1, 'failure': 0, 'error': 0, 'skipped': 1}, 0),
    ('<skipped type="pytest.xfail"/>', {'testcases': 1, 'failure': 0, 'error': 0, 'skipped': 1}, 0),
    ('<error/><error/>', {'testcases': 1, 'failure': 0, 'error': 2, 'skipped': 0}, 1),
    ('<skipped/><error/>', {'testcases': 1, 'failure': 0, 'error': 1, 'skipped': 1}, 1),
])
def test_python_junit_pytest_properties_skips_and_multiple_error_reports(tmp_path, outcomes, counts, exit_code):
    # Matches pytest 9.1.1 LogXML's flat testsuites/testsuite/case form. Failure
    # counts are outcome children, which can exceed testcase count on teardown.
    xml = f'''<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests"><testsuite name="pytest" tests="1"
 failures="{counts['failure']}" errors="{counts['error']}" skipped="{counts['skipped']}" time="0.1">
 <properties><property name="platform" value="fixture"/></properties>
 <testcase classname="test_example" name="one" time="0.1"><properties><property name="x" value="y"/></properties>{outcomes}<system-out>captured</system-out></testcase>
</testsuite></testsuites>'''
    (tmp_path / 'junit.pending.xml').write_text(xml)
    report = {'passed': exit_code == 0, 'complete': True, 'scenarios': [
        {'status': 'passed' if exit_code == 0 else 'failed', 'exitCode': exit_code,
         'reason': None, 'cleanup': {'remaining': [], 'terminated': 0}}]}
    assert runner.finish_python_report(tmp_path, report) == exit_code
    assert report['junit']['status'] == 'parsed' and report['junit']['counts'] == counts
    assert report['pytestSessionComplete'] and report['passed'] is (exit_code == 0)


def test_python_nested_owner_lineage_retains_ancestors_without_reusing_local_token():
    outer = runner.child_ownership({}, '1' * 32)
    inner = runner.child_ownership(outer, '2' * 32)
    deepest = runner.child_ownership(inner, '3' * 32)
    assert outer == {runner.OWNER_ENV: '1' * 32, runner.ANCESTOR_ENV: ''}
    assert inner == {runner.OWNER_ENV: '2' * 32, runner.ANCESTOR_ENV: '1' * 32}
    assert deepest == {runner.OWNER_ENV: '3' * 32,
                       runner.ANCESTOR_ENV: '1' * 32 + ',' + '2' * 32}
    encoded = lambda env: b'\0'.join((key + '=' + value).encode() for key, value in env.items())
    assert runner.environment_owns(encoded(deepest), '1' * 32)
    assert runner.environment_owns(encoded(deepest), '2' * 32)
    assert runner.environment_owns(encoded(deepest), '3' * 32)
    assert not runner.environment_owns(encoded(outer), '2' * 32)
    assert not runner.environment_owns(encoded(inner), '3' * 32)
    sibling = runner.child_ownership(outer, '4' * 32)
    assert not runner.environment_owns(encoded(sibling), '2' * 32)
    assert runner.owner_lineage({runner.OWNER_ENV: '1' * 32}) == ['1' * 32]  # Existing direct tag.
    assert not runner.environment_owns(b'UNRELATED=value\0', '1' * 32)


def test_python_nested_owner_limit_refuses_without_truncating_outer_owner():
    environment = {}
    for index in range(runner.MAX_OWNER_ANCESTORS + 1):
        environment = runner.child_ownership(environment, f'{index:032x}')
    assert len(environment[runner.ANCESTOR_ENV]) == runner.MAX_OWNER_ANCESTORS * 33 - 1
    assert runner.owner_lineage(environment)[0] == '0' * 32
    before = dict(environment)
    with pytest.raises(OSError, match='limit reached'):
        runner.child_ownership(environment, 'f' * 32)
    assert environment == before
    with pytest.raises(OSError, match='fresh local'):
        runner.child_ownership({runner.OWNER_ENV: 'f' * 32}, 'f' * 32)


@pytest.mark.parametrize('shape', [
    'oversized', 'bad-token', 'empty-token', 'duplicate', 'self-ancestor',
    'missing-owner', 'bad-owner', 'empty-owner', 'non-ascii',
])
def test_python_nested_owner_invalid_inheritance_refuses_before_launch(tmp_path, monkeypatch, shape):
    fields = {runner.OWNER_ENV: 'a' * 32, runner.ANCESTOR_ENV: 'b' * 32}
    if shape == 'oversized':
        fields[runner.ANCESTOR_ENV] = 'b' * (runner.MAX_OWNER_ANCESTORS * 33)
    elif shape == 'bad-token':
        fields[runner.ANCESTOR_ENV] = '../not-an-owner'
    elif shape == 'empty-token':
        fields[runner.ANCESTOR_ENV] += ','
    elif shape == 'duplicate':
        fields[runner.ANCESTOR_ENV] += ',' + 'b' * 32
    elif shape == 'self-ancestor':
        fields[runner.ANCESTOR_ENV] = fields[runner.OWNER_ENV]
    elif shape == 'missing-owner':
        fields.pop(runner.OWNER_ENV)
    elif shape == 'bad-owner':
        fields[runner.OWNER_ENV] = 'not-an-owner'
    elif shape == 'empty-owner':
        fields[runner.OWNER_ENV] = ''
    else:
        fields[runner.ANCESTOR_ENV] = '\N{SNOWMAN}'
    for name in (runner.OWNER_ENV, runner.ANCESTOR_ENV):
        monkeypatch.delenv(name, raising=False)
    for name, value in fields.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **k: pytest.fail('Invalid lineage cannot launch'))
    # A scenario override cannot repair or hide invalid inherited ownership.
    row = scenario('invalid-owner', 'pass')
    row['env'] = {runner.OWNER_ENV: 'c' * 32, runner.ANCESTOR_ENV: ''}
    code, report, _ = execute(tmp_path, [row])
    assert code == 1 and not report['passed']
    assert report['scenarios'][0]['executionError'] == 'OSError'
    assert report['scenarios'][0]['cleanup'] == {'remaining': [], 'terminated': 0}


@pytest.mark.parametrize('shape', ['duplicate-owner', 'duplicate-ancestors', 'non-ascii'])
def test_python_nested_owner_inspection_rejects_ambiguous_fields(shape):
    owner = (runner.OWNER_ENV + '=' + 'a' * 32).encode()
    ancestor = (runner.ANCESTOR_ENV + '=' + 'b' * 32).encode()
    data = {'duplicate-owner': owner + b'\0' + owner,
            'duplicate-ancestors': owner + b'\0' + ancestor + b'\0' + ancestor,
            'non-ascii': owner + b'\0' + runner.ANCESTOR_ENV.encode() + b'=\xff'}[shape]
    with pytest.raises(OSError):
        runner.environment_owns(data, 'a' * 32)


def finish_nested_fixture_identities(paths):
    """Fallback for these tests only: kill recorded PID/births, never token scans."""
    identities = [json.loads(path.read_text()) for path in paths if path.exists()]
    for identity in identities:
        try:
            handle = os.pidfd_open(identity['pid'])
            try:
                fields = Path(f'/proc/{identity["pid"]}/stat').read_text().rsplit(')', 1)[1].split()
                if fields[19] == identity['birth'] and fields[0] != 'Z':
                    signal.pidfd_send_signal(handle, signal.SIGKILL)
            finally:
                os.close(handle)
        except (FileNotFoundError, ProcessLookupError):
            pass
    deadline = runner.time.monotonic() + 3
    while True:
        live = []
        for identity in identities:
            try:
                fields = Path(f'/proc/{identity["pid"]}/stat').read_text().rsplit(')', 1)[1].split()
                if fields[19] == identity['birth'] and fields[0] != 'Z':
                    live.append(identity['pid'])
            except (FileNotFoundError, ProcessLookupError):
                pass
        if not live:
            return
        assert runner.time.monotonic() < deadline, f'Fixture cleanup did not settle: {live}'
        runner.time.sleep(.02)


@pytest.mark.parametrize('mode', ['timeout', 'cancelled', 'unreadable'])
def test_python_nested_detached_owner_survives_inner_loss_without_false_outer_clear(tmp_path, monkeypatch, mode):
    leader, child, detached = [tmp_path / name for name in ('leader.json', 'child.json', 'detached.json')]
    ready, held = tmp_path / 'ready', tmp_path / 'inner-cleanup-held'
    record = '''
def record(path):
    pid = os.getpid()
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
    temporary = Path(path).with_suffix('.pending')
    temporary.write_text(json.dumps({'pid':pid,'birth':fields[19],
        'group':os.getpgrp(),'owner':os.environ.get('AMPLIFIER_BROWSER_CHECK_OWNER'),
        'ancestors':os.environ.get('AMPLIFIER_BROWSER_CHECK_ANCESTORS','')}))
    temporary.replace(path)
'''
    grandchild_source = ('import os,json,signal,time;from pathlib import Path\n' + record +
                         f'\nrecord({str(detached)!r})\nsignal.signal(signal.SIGTERM,signal.SIG_IGN)\ntime.sleep(60)')
    child_source = f'''
import os,json,subprocess,sys,time
from pathlib import Path
{record}
record({str(child)!r})
p = subprocess.Popen([sys.executable,'-c',{grandchild_source!r}],start_new_session=True)
deadline = time.monotonic()+5
while not Path({str(detached)!r}).exists():
    assert time.monotonic()<deadline
    time.sleep(.01)
Path({str(ready)!r}).touch()
time.sleep(60)
'''
    inner_source = f'''
import importlib.util,os,json,signal,sys,time
from pathlib import Path
{record}
record({str(leader)!r})
spec=importlib.util.spec_from_file_location('inner_runner',{str(ROOT / 'scripts/browser_check_runner.py')!r})
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
def held_cleanup(*args,**kwargs):
    signal.signal(signal.SIGINT,signal.SIG_IGN)
    signal.signal(signal.SIGTERM,signal.SIG_IGN)
    Path({str(held)!r}).touch()
    time.sleep(60)
    raise AssertionError('Inner cleanup must not finish before forced loss')
r.retire_group=held_cleanup
r.run_scenarios(Path({str(tmp_path)!r}),{{'schemaVersion':1,'scenarios':[
    {{'id':'inner','command':[sys.executable,'-c',{child_source!r}]}}]}},
    Path({str(tmp_path / 'inner-results')!r}),cwd=Path({str(tmp_path)!r}),budget=20,case_timeout=20)
'''
    original_clock, original_open = runner.time.monotonic, Path.open
    retire, popen = runner.retire_group, runner.subprocess.Popen
    spawned, sent = [], []
    protected_path = None
    def outer_clock():
        if ready.exists():
            if mode == 'cancelled' and not sent:
                sent.append(True)
                os.kill(os.getpid(), signal.SIGTERM)  # Current outer handler only.
            elif mode != 'cancelled':
                return original_clock() + 100
        return original_clock()
    def track(*args, **kwargs):
        process = popen(*args, **kwargs)
        spawned.append(process)
        return process
    def protected(path, *args, **kwargs):
        if path == protected_path:
            raise PermissionError('Nested descendant identity unavailable')
        return original_open(path, *args, **kwargs)
    def inspect_after_inner_stop(*args, **kwargs):
        nonlocal protected_path
        until = original_clock() + 5
        while not held.exists() and original_clock() < until:
            runner.time.sleep(.01)
        assert held.exists(), 'Outer interruption must reach the inner runner before forced cleanup'
        # Inject only at cleanup, after SIGINT used readable ownership.
        if mode == 'unreadable':
            protected_path = Path('/proc') / str(json.loads(detached.read_text())['pid']) / 'environ'
            monkeypatch.setattr(Path, 'open', protected)
        return retire(*args, **kwargs)
    unrelated = popen([sys.executable, '-c', 'import time;time.sleep(60)'], start_new_session=True)
    try:
        monkeypatch.setattr(runner.time, 'monotonic', outer_clock)
        monkeypatch.setattr(runner.subprocess, 'Popen', track)
        monkeypatch.setattr(runner, 'retire_group', inspect_after_inner_stop)
        code, report, _ = bounded_execute(tmp_path, inner_source, budget=15, case_timeout=15)
        row, = report['scenarios']
        assert code == 1 and not report['passed']
        assert row['reason'] == ('cancelled' if mode == 'cancelled' else 'timeout')
        assert row['interrupt']['sent'] and held.exists()
        parent, nested, orphan = [json.loads(path.read_text()) for path in (leader, child, detached)]
        assert parent['owner'] != nested['owner'] == orphan['owner']
        assert parent['owner'] in nested['ancestors'].split(',') == orphan['ancestors'].split(',')
        assert parent['group'] != nested['group'] != orphan['group']
        assert unrelated.poll() is None
        if mode == 'unreadable':
            assert row['cleanup']['remaining'] == ['unknown']
        else:
            assert row['cleanup']['remaining'] == []
            assert orphan['pid'] in [item['pid'] for item in row['cleanup']['observedBeforeTermination']]
            for identity in (parent, nested, orphan):
                path = Path(f'/proc/{identity["pid"]}/stat')
                assert not path.exists() or path.read_text().rsplit(')', 1)[1].split()[0] == 'Z'
    finally:
        monkeypatch.setattr(Path, 'open', original_open)
        monkeypatch.setattr(runner.time, 'monotonic', original_clock)
        try:
            finish_nested_fixture_identities((leader, child, detached))
        finally:
            try:
                for process in spawned:
                    if process.poll() is None:
                        process.kill()  # Exact owned Popen, including failure before leader record.
                    process.wait(timeout=3)
            finally:
                unrelated.terminate()
                unrelated.wait(timeout=3)


@pytest.mark.parametrize('bounded', [False, True])
def test_python_inner_cleanup_preserves_outer_parent_and_sibling(tmp_path, bounded):
    sibling = tmp_path / 'sibling.json'
    source = f'''
import importlib.util,json,os,subprocess,sys
from pathlib import Path
spec=importlib.util.spec_from_file_location('inner_runner',{str(ROOT / 'scripts/browser_check_runner.py')!r})
r=importlib.util.module_from_spec(spec);spec.loader.exec_module(r)
outer=os.environ[r.OWNER_ENV]
p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True)
birth=Path(f'/proc/{{p.pid}}/stat').read_text().rsplit(')',1)[1].split()[19]
Path({str(sibling)!r}).write_text(json.dumps({{'pid':p.pid,'birth':birth}}))
try:
    command=[sys.executable,'-c','import os,json;print(json.dumps({{key:os.environ[key] for key in ("AMPLIFIER_BROWSER_CHECK_OWNER","AMPLIFIER_BROWSER_CHECK_ANCESTORS")}}))']
    row={{'id':'inner','command':command,
         'env':{{r.OWNER_ENV:'invalid-row-owner',r.ANCESTOR_ENV:''}}}}
    output=Path({str(tmp_path / 'inner-isolation')!r})
    code=r.run_scenarios(Path({str(tmp_path)!r}),{{'schemaVersion':1,'scenarios':[row]}},output,
        cwd=Path({str(tmp_path)!r}),log_limit={65536 if bounded else None!r})
    assert code==0 and p.poll() is None
    receipt=json.loads((output/'results.json').read_text())
    assert receipt['scenarios'][0]['cleanup']=={{'remaining':[],'terminated':0}}
    inherited=json.loads((output/'inner.log').read_text())
    assert inherited[r.OWNER_ENV]!=outer
    assert inherited[r.ANCESTOR_ENV].split(',')[-1]==outer
    baseline=r.process_identities()
    baseline.pop(os.getpid());baseline.pop(p.pid)
    # Also inspect these actual environments without their preexisting exemption.
    members=r.owned_members(-1,inherited[r.OWNER_ENV],{{}},baseline)
    assert os.getpid() not in members and p.pid not in members
finally:
    p.terminate();p.wait(timeout=3)
'''
    try:
        code, report, _ = execute(tmp_path, [scenario('outer', source)], case_timeout=15)
        assert code == 0 and report['passed']
        assert report['scenarios'][0]['cleanup'] == {'remaining': [], 'terminated': 0}
    finally:
        finish_nested_fixture_identities((sibling,))


@pytest.fixture
def cleanup_processes(monkeypatch):
    """Synthetic /proc and pidfds; no real process, scan or signal operation."""
    import errno
    from types import SimpleNamespace
    originals = {name: getattr(Path, name) for name in ('iterdir', 'read_text', 'stat', 'open', 'readlink')}
    original_close = os.close

    def configure(fault, count=1, *, environment=None):
        pids = list(range(91001, 91001 + count))
        births = {pid: str(12300 + i) for i, pid in enumerate(pids)}
        live, handles, denied, calls = set(pids), {}, set(), []
        token = 'a' * 32
        target = pids[-1]

        def refusal():
            error = PermissionError(errno.EACCES, 'SECRET exception text', '/private/SECRET/path')
            # Exception-owned fields are not diagnostic authority.
            error._cleanup_receipt = {'remaining': [], 'terminated': 0, 'private': 'SECRET'}
            error._cleanup_failure = {'operation': 'SECRET', 'ownership': 'proven'}
            return error

        def operation(name, pid):
            calls.append((name, pid))
            if (pid == target or name == 'proc_iter') and name == fault:
                raise refusal()

        def iterdir(path):
            if path != Path('/proc'):
                return originals['iterdir'](path)
            operation('proc_iter', None)
            return iter(Path('/proc') / str(pid) for pid in pids if pid in live)

        def read_text(path, *args, **kwargs):
            if path.parent.parent != Path('/proc') or path.name != 'stat':
                return originals['read_text'](path, *args, **kwargs)
            pid = int(path.parent.name)
            name = ('identity_recheck' if pid in handles.values() else
                    'post_denial_stat' if pid in denied else 'stat')
            operation(name, pid)
            denied.discard(pid)
            fields = ['0'] * 20
            fields[0], fields[1], fields[2], fields[19] = 'S', '1', '88001', births[pid]
            return f'{pid} (SECRET command) ' + ' '.join(fields)

        def uid_stat(path, *args, **kwargs):
            if path.parent != Path('/proc') or not path.name.isdigit():
                return originals['stat'](path, *args, **kwargs)
            operation('uid_stat', int(path.name))
            return SimpleNamespace(st_uid=os.geteuid())

        def open_environ(path, *args, **kwargs):
            if path.parent.parent != Path('/proc') or path.name != 'environ':
                return originals['open'](path, *args, **kwargs)
            pid = int(path.parent.name)
            try:
                operation('environ_open', pid)
                if fault == 'post_denial_stat' and pid == target:
                    raise refusal()
            except PermissionError:
                denied.add(pid)
                raise
            class Stream:
                def __enter__(self):
                    return self
                def read(self, size):
                    assert size == 1024 * 1024 + 1
                    try:
                        operation('environ_read', pid)
                    except PermissionError:
                        denied.add(pid)
                        raise
                    owner = token if environment is None else environment[runner.OWNER_ENV]
                    return (runner.OWNER_ENV + '=' + owner + '\0PRIVATE=SECRET\0').encode()
                def __exit__(self, *args):
                    try:
                        operation('environ_close', pid)
                    except PermissionError:
                        denied.add(pid)
                        raise
            return Stream()

        def readlink(path):
            if path.parent.parent == Path('/proc') and path.name == 'exe':
                return Path('/private/SECRET/python')
            return originals['readlink'](path)

        def pidfd_open(pid):
            assert pid in pids  # Never pass through to the host.
            operation('pidfd_open', pid)
            handle = pid + 100000
            handles[handle] = pid
            return handle

        def send_signal(handle, sig):
            assert handle in handles and sig in (signal.SIGTERM, signal.SIGKILL)
            pid = handles[handle]
            operation('signal', pid)
            live.discard(pid)  # Simulated disappearance on the next existing scan.

        def close(handle):
            if handle not in handles:
                # run_scenarios writes its test-owned evidence using real FDs.
                # Only the explicitly fake pidfds above are syscall-injected.
                return original_close(handle)
            pid = handles.pop(handle)
            operation('pidfd_close', pid)

        for name, func in [('iterdir', iterdir), ('read_text', read_text), ('stat', uid_stat),
                           ('open', open_environ), ('readlink', readlink)]:
            monkeypatch.setattr(Path, name, func)
        monkeypatch.setattr(runner.os, 'pidfd_open', pidfd_open)
        monkeypatch.setattr(runner.signal, 'pidfd_send_signal', send_signal)
        monkeypatch.setattr(runner.os, 'close', close)
        ticks = iter(range(10000))
        monkeypatch.setattr(runner.time, 'monotonic', lambda: next(ticks))
        monkeypatch.setattr(runner.time, 'sleep', lambda seconds: None)
        return SimpleNamespace(pids=pids, births=births, live=live, calls=calls,
                               token=token, group=88000, handles=handles)
    return configure


@pytest.mark.parametrize('operation', [
    'proc_iter', 'stat', 'uid_stat', 'environ_open', 'environ_read', 'environ_close',
    'post_denial_stat', 'pidfd_open', 'identity_recheck', 'signal', 'pidfd_close',
])
def test_cleanup_failure_receipt_identifies_exact_denied_operation(cleanup_processes, operation):
    import errno
    fixture = cleanup_processes(operation)
    receipt = runner.retire_group(fixture.group, fixture.token, {})
    owned = operation in {'pidfd_open', 'identity_recheck', 'signal', 'pidfd_close'}
    expected = {'phase': 'termination' if owned else 'grace', 'operation': operation,
                'errorType': 'PermissionError', 'errno': errno.EACCES,
                'ownership': 'proven' if owned else 'unknown'}
    if operation != 'proc_iter':
        expected['pid'] = fixture.pids[0]
    if operation not in {'stat', 'proc_iter'}:
        expected['startTime'] = fixture.births[fixture.pids[0]]
    assert receipt['failure'] == expected
    assert receipt['remaining'] == ['unknown']
    assert receipt['terminated'] == (1 if owned else None)
    attempts = receipt['signalAttempts']
    assert attempts['attempted'] == int(operation in {'signal', 'pidfd_close'})
    assert attempts['returned'] == int(operation == 'pidfd_close')
    assert attempts['failed'] == int(operation == 'signal')
    assert attempts['disappeared'] == attempts['omitted'] == 0
    assert fixture.calls.count((operation, None if operation == 'proc_iter' else fixture.pids[0])) == 1
    if operation in {'environ_open', 'environ_read', 'environ_close', 'post_denial_stat'}:
        assert fixture.calls.count(('post_denial_stat', fixture.pids[0])) == 1
        assert fixture.calls.count(('environ_open', fixture.pids[0])) == 1
    if operation in {'identity_recheck', 'signal', 'pidfd_close'}:
        assert fixture.calls.count(('pidfd_close', fixture.pids[0])) == 1
    assert not fixture.handles
    encoded = json.dumps(receipt)
    assert 'SECRET' not in encoded and '/private' not in encoded and '/proc' not in encoded
    assert fixture.token not in encoded and runner.OWNER_ENV not in encoded


@pytest.mark.parametrize('drain_failed', [False, True])
def test_cleanup_failure_receipt_keeps_prior_signal_and_capture_error(cleanup_processes, drain_failed):
    fixture = cleanup_processes('signal', count=2)
    def drain():
        if drain_failed:
            raise OSError('SECRET disk failure')
    receipt = runner.retire_group(fixture.group, fixture.token, {}, drain=drain)
    assert receipt['remaining'] == ['unknown'] and receipt['terminated'] == 2
    assert receipt['failure']['pid'] == fixture.pids[1]
    assert receipt['signalAttempts'] == {
        'attempted': 2, 'returned': 1, 'failed': 1, 'disappeared': 0, 'omitted': 0,
        'items': [{'pid': pid, 'startTime': fixture.births[pid], 'signal': 'SIGTERM',
                   'outcome': 'returned' if index == 0 else 'failed'}
                  for index, pid in enumerate(fixture.pids)]}
    assert receipt.get('drainError') == ('OSError' if drain_failed else None)
    assert len(receipt['observedBeforeTermination']) == 2
    assert fixture.live == {fixture.pids[1]}
    assert 'SECRET' not in json.dumps(receipt)


def test_cleanup_failure_receipt_bounds_signal_details_without_losing_counts(cleanup_processes):
    fixture = cleanup_processes('signal', count=41)
    receipt = runner.retire_group(fixture.group, fixture.token, {})
    assert receipt['terminated'] == 41 and receipt['remaining'] == ['unknown']
    assert receipt['signalAttempts']['attempted'] == 41
    assert receipt['signalAttempts']['returned'] == 40 and receipt['signalAttempts']['failed'] == 1
    assert len(receipt['signalAttempts']['items']) == 32 and receipt['signalAttempts']['omitted'] == 9
    assert len(receipt['observedBeforeTermination']) == 32 and receipt['omittedProcessDetails'] == 9
    assert receipt['failure']['pid'] == fixture.pids[-1]
    assert len(json.dumps(receipt)) < 12000


def test_cleanup_failure_receipt_success_uses_existing_scan_and_signal_sequence(cleanup_processes):
    fixture = cleanup_processes(None)
    receipt = runner.retire_group(fixture.group, fixture.token, {})
    assert receipt['remaining'] == [] and receipt['terminated'] == 1
    assert 'failure' not in receipt
    assert receipt['signalAttempts'] == {
        'attempted': 1, 'returned': 1, 'failed': 0, 'disappeared': 0, 'omitted': 0,
        'items': [{'pid': fixture.pids[0], 'startTime': fixture.births[fixture.pids[0]],
                   'signal': 'SIGTERM', 'outcome': 'returned'}]}
    assert [op for op, _ in fixture.calls] == [
        'proc_iter', 'stat', 'uid_stat', 'environ_open', 'environ_read', 'environ_close',
        'proc_iter', 'stat', 'stat', 'stat',  # initial scan + two existing metadata checks
        'proc_iter', 'stat', 'pidfd_open', 'identity_recheck', 'signal', 'pidfd_close',
        'proc_iter', 'proc_iter']  # post-TERM wait and pre-KILL check; no extra scan
    assert not fixture.live and not fixture.handles


@pytest.mark.parametrize('operation', ['stat', 'signal', 'pidfd_close'])
def test_cleanup_failure_receipt_keeps_next_scenario_unrun(tmp_path, monkeypatch, cleanup_processes, operation):
    from types import SimpleNamespace
    environment = {}
    fixture = cleanup_processes(operation, environment=environment)
    monkeypatch.setattr(runner, 'process_identities', lambda: {})
    launches = []
    def wait(*, timeout):
        pytest.fail('Injected unsafe cleanup must not reach process.wait')
    def popen(*args, **kwargs):
        assert not launches and kwargs['start_new_session'] is True
        # Detached fake descendants inherit this launch's real owner token.
        # Keep only that field in memory, not the caller's whole environment.
        owner = kwargs['env'][runner.OWNER_ENV]
        assert re.fullmatch(r'[0-9a-f]{32}', owner)
        environment[runner.OWNER_ENV] = owner
        launches.append(args[0])
        return SimpleNamespace(pid=fixture.group, poll=lambda: 0, wait=wait, returncode=0)
    monkeypatch.setattr(runner.subprocess, 'Popen', popen)
    code, report, output = execute(tmp_path, [scenario('first', 'pass'), scenario('later', 'pass')])
    first, later = report['scenarios']
    assert set(environment) == {runner.OWNER_ENV} and len(launches) == 1
    assert fixture.calls.count((operation, fixture.pids[0])) == 1
    assert code == 1 and not report['passed'] and not report['complete']
    assert first['status'] == 'failed' and first['exitCode'] == 0
    assert first['cleanup']['remaining'] == ['unknown']
    assert first['cleanup']['failure']['operation'] == operation
    owned = operation != 'stat'
    assert first['cleanup']['failure']['ownership'] == ('proven' if owned else 'unknown')
    assert first['cleanup']['terminated'] == (1 if owned else None)
    attempts = first['cleanup']['signalAttempts']
    assert attempts['attempted'] == int(owned)
    assert attempts['returned'] == int(operation == 'pidfd_close')
    assert attempts['failed'] == int(operation == 'signal')
    if owned:
        assert fixture.calls.count(('environ_read', fixture.pids[0])) == 1
        assert first['cleanup']['observedBeforeTermination'][0]['processGroup'] == 88001
        assert fixture.group == 88000  # Ownership came from the token, not the group.
    assert not fixture.handles
    assert later['status'] == 'unrun' and later['reason'] == 'unsafe_cleanup'
    assert len(launches) == 1 and not (output / 'later.log').exists()
    assert 'SECRET' not in json.dumps(first['cleanup'])
    assert all(value not in json.dumps(report) for value in environment.values())


def test_cleanup_failure_receipt_fallback_does_not_trust_exception_payload():
    error = PermissionError(13, 'SECRET', '/private/SECRET')
    error._cleanup_receipt = {'remaining': [], 'terminated': 0, 'secret': 'SECRET'}
    error._cleanup_failure = {'phase': 'SECRET', 'ownership': 'proven'}
    receipt = runner.unknown_cleanup(error)
    assert receipt == {'remaining': ['unknown'], 'terminated': None, 'signalAttempts': None,
        'error': 'PermissionError', 'failure': {'phase': 'unknown', 'operation': 'retire_group',
        'errorType': 'PermissionError', 'errno': 13, 'ownership': 'unknown'}}
    assert runner.cleanup_failure(error, 'SECRET', 'SECRET', pid=-1, birth='SECRET',
                                  ownership='SECRET') == {
        'phase': 'unknown', 'operation': 'unknown', 'errorType': 'PermissionError',
        'errno': 13, 'ownership': 'unknown'}


def test_cleanup_failure_receipt_wait_timeout_preserves_signal_progress(tmp_path, monkeypatch):
    from types import SimpleNamespace
    progress = {'remaining': [], 'terminated': 1, 'drainError': 'OSError',
                'signalAttempts': {'attempted': 1, 'returned': 1, 'failed': 0,
                                  'disappeared': 0, 'omitted': 0, 'items': []}}
    def wait(*, timeout):
        assert timeout == 2
        raise subprocess.TimeoutExpired(['/private/SECRET/command'], timeout)
    monkeypatch.setattr(runner, 'process_identities', lambda: {})
    monkeypatch.setattr(runner.subprocess, 'Popen', lambda *a, **kw:
                        SimpleNamespace(pid=91000, poll=lambda: 0, wait=wait, returncode=0))
    monkeypatch.setattr(runner, 'retire_group', lambda *a, **kw: dict(progress))
    code, report, _ = execute(tmp_path, [scenario('first', 'pass'), scenario('later', 'pass')])
    receipt = report['scenarios'][0]['cleanup']
    assert code == 1 and receipt['remaining'] == ['unknown']
    assert receipt['terminated'] == 1 and receipt['signalAttempts'] == progress['signalAttempts']
    assert receipt['drainError'] == 'OSError' and receipt['error'] == 'WaitTimeout'
    assert receipt['failure'] == {'phase': 'wait', 'operation': 'process_wait',
                                 'errorType': 'TimeoutExpired', 'pid': 91000, 'ownership': 'unknown'}
    assert report['scenarios'][1]['reason'] == 'unsafe_cleanup'
    assert 'SECRET' not in json.dumps(receipt)


def owned_registry_fixture(tmp_path):
    host = tmp_path / 'tests/web/browser-checks.json'
    client = tmp_path / 'components/web-client/tests/browser-checks.json'
    selection = tmp_path / 'components/web-client.source.json'
    host.parent.mkdir(parents=True)
    client.parent.mkdir(parents=True)
    host.write_text(json.dumps({'schemaVersion': 1, 'scenarioOrder': ['client-case', 'host-case'],
                                'scenarios': [scenario('host-case', 'pass')]}))
    client.write_text(json.dumps({'schemaVersion': 1, 'scenarios': [
        {**scenario('client-case', 'pass'), 'env': {'PROOF': '{root}/output/client'}}]}))
    selection.write_text(json.dumps({'delivery': {'type': 'directory', 'path': 'components/web-client'}}))
    return host, client, selection


def test_split_registry_initialization_preserves_order_and_binds_both_sources(tmp_path):
    host, client, selection = owned_registry_fixture(tmp_path)
    plan, proof = runner.load_plan(tmp_path, host)
    assert [row['id'] for row in plan['scenarios']] == ['client-case', 'host-case']
    assert plan['scenarios'][0]['cwd'] == '.build/web-client'
    assert plan['scenarios'][0]['env'] == {'PROOF': '{root}/output/client'}
    assert 'cwd' not in plan['scenarios'][1]
    assert proof['registrySha256'] == {'unified': runner.digest(host), 'client': runner.digest(client)}
    assert proof['clientSelectionSha256'] == runner.digest(selection)
    assert not (tmp_path / '.build').exists(), 'Reading initial coverage must not prepare or execute the client'


def test_two_bounded_registries_compose_without_reducing_coverage():
    host_rows = [scenario(f'host-{index}', 'pass') for index in range(runner.OWNER_SCENARIO_LIMIT)]
    client_rows = [scenario(f'client-{index}', 'pass') for index in range(runner.OWNER_SCENARIO_LIMIT)]
    order = [row['id'] for row in host_rows + client_rows]
    host = {'schemaVersion': 1, 'scenarios': host_rows, 'scenarioOrder': order}
    client = {'schemaVersion': 1, 'scenarios': client_rows}
    plan = runner.compose_browser_plan(host, client)
    assert [row['id'] for row in runner.validate_plan(plan)] == order
    report = runner.initial_report(plan, {})
    assert len(report['scenarios']) == runner.ASSEMBLED_SCENARIO_LIMIT
    assert all(row['status'] == 'unrun' for row in report['scenarios'])
    assert not report['passed'] and not report['complete']


@pytest.mark.parametrize('fault', ['host-over-limit', 'client-over-limit', 'assembled-over-limit',
                                  'missing', 'duplicate', 'not-a-list'])
def test_assembled_inventory_keeps_owner_bounds_and_exact_membership(fault):
    host_rows = [scenario(f'host-{index}', 'pass') for index in range(146)]
    client_rows = [scenario(f'client-{index}', 'pass') for index in range(66)]
    host = {'schemaVersion': 1, 'scenarios': host_rows,
            'scenarioOrder': [row['id'] for row in host_rows + client_rows]}
    client = {'schemaVersion': 1, 'scenarios': client_rows}
    if fault == 'host-over-limit':
        host['scenarios'] = [scenario(f'host-{index}', 'pass') for index in range(201)]
    elif fault == 'client-over-limit':
        client['scenarios'] = [scenario(f'client-{index}', 'pass') for index in range(201)]
    elif fault == 'missing':
        host['scenarioOrder'].pop()
    elif fault == 'duplicate':
        client['scenarios'][-1] = host_rows[0]
    elif fault == 'not-a-list':
        host['scenarios'] = {}
    with pytest.raises(ValueError):
        if fault == 'assembled-over-limit':
            runner.validate_plan({'schemaVersion': 1, 'scenarios': [
                scenario(f'case-{index}', 'pass') for index in range(runner.ASSEMBLED_SCENARIO_LIMIT + 1)]})
        else:
            runner.compose_browser_plan(host, client)


@pytest.mark.parametrize('fault', ['missing-client', 'duplicate-id', 'missing-order-id',
                                  'extra-order-id', 'unknown-order-id', 'duplicate-order-id', 'stale-prepared'])
def test_split_registry_never_falls_back_or_loses_coverage(tmp_path, fault):
    host, client, selection = owned_registry_fixture(tmp_path)
    if fault == 'missing-client':
        client.unlink()
    elif fault == 'duplicate-id':
        client.write_text(json.dumps({'schemaVersion': 1, 'scenarios': [scenario('host-case', 'pass')]}))
    elif fault in {'missing-order-id', 'extra-order-id', 'unknown-order-id', 'duplicate-order-id'}:
        plan = json.loads(host.read_text())
        plan['scenarioOrder'] = {
            'missing-order-id': ['host-case'],
            'extra-order-id': ['client-case', 'host-case', 'extra-case'],
            'unknown-order-id': ['client-case', 'extra-case'],
            'duplicate-order-id': ['host-case', 'host-case'],
        }[fault]
        host.write_text(json.dumps(plan))
    else:
        prepared = tmp_path / '.build/web-client'
        prepared.mkdir(parents=True)
        (prepared / '.client-source.json').write_text('{}')
    with pytest.raises((ValueError, FileNotFoundError)):
        runner.load_plan(tmp_path, host)


def test_repository_delivery_requires_prepared_registry_and_records_actual_bytes(tmp_path):
    host, _, selection = owned_registry_fixture(tmp_path)
    selection.write_text(json.dumps({'delivery': {'type': 'repository', 'repository': 'example.invalid/client'}}))
    with pytest.raises(ValueError, match='Prepare the selected repository'):
        runner.load_plan(tmp_path, host)
    prepared = tmp_path / '.build/web-client'
    (prepared / 'tests').mkdir(parents=True)
    (prepared / '.client-source.json').write_bytes(selection.read_bytes())
    registry = prepared / 'tests/browser-checks.json'
    registry.write_text(json.dumps({'schemaVersion': 1, 'scenarios': [scenario('client-case', 'pass')]}))
    plan, proof = runner.load_plan(tmp_path, host)
    assert proof['registrySha256']['client'] == runner.digest(registry)
    assert plan['scenarios'][0]['id'] == 'client-case'


def test_only_explicit_historical_registry_selects_legacy_working_directory(tmp_path):
    legacy = tmp_path / 'frontend/tests/browser-checks.json'
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps({'schemaVersion': 1, 'scenarios': [scenario('legacy', 'pass')]}))
    plan, proof = runner.load_plan(tmp_path, legacy)
    assert plan['scenarios'][0]['cwd'] == 'frontend'
    assert proof['browserLayout'] == 'legacy-frontend'
    custom = tmp_path / 'custom.json'
    custom.write_bytes(legacy.read_bytes())
    plan, proof = runner.load_plan(tmp_path, custom)
    assert 'cwd' not in plan['scenarios'][0] and 'browserLayout' not in proof


def test_runner_executes_each_explicit_owner_cwd_without_changing_environment_root(tmp_path):
    source = 'import os;from pathlib import Path;print(Path.cwd());print(os.environ["PROOF"])'
    host = {**scenario('host-owner', source), 'env': {'PROOF': '{root}/output/host'}}
    client = {**scenario('client-owner', source), 'cwd': '.build/web-client',
              'env': {'PROOF': '{root}/output/client'}}
    code, report, output = execute(tmp_path, [host, client])
    assert code == 0 and report['passed']
    assert (output / 'host-owner.log').read_text().splitlines() == [str(tmp_path), str(tmp_path / 'output/host')]
    assert (output / 'client-owner.log').read_text().splitlines() == [str(tmp_path / '.build/web-client'), str(tmp_path / 'output/client')]
    assert all(row['cleanup'] == {'remaining': [], 'terminated': 0} for row in report['scenarios'])


def test_current_composed_registry_owns_every_executable_and_both_mixed_suites():
    host_path = ROOT / 'tests/web/browser-checks.json'
    plan, proof = runner.load_plan(ROOT, host_path)
    navigation_ids = agent_navigation_browser_additions(plan['scenarios'], set(), current=True)
    client_addition_ids = input_status_and_action_spacing_browser_additions(plan['scenarios'], set(), current=True)
    retained_ids = retained_update_recovery_browser_addition(plan['scenarios'])
    appearance_ids = appearance_lifecycle_browser_addition(plan['scenarios'])
    responsive_ids = sidebar_responsive_browser_addition(plan['scenarios'])
    notices_ids = shared_notices_motion_browser_addition(plan['scenarios'])
    preview_ids = attachment_preview_browser_addition(plan['scenarios'])
    approval_ids = external_approval_browser_addition(plan['scenarios'])
    multiparty_ids = external_multiparty_browser_addition(plan['scenarios'])
    shared_room_ids = shared_room_browser_addition(plan['scenarios'])
    repair_ids = installation_repair_browser_addition(plan['scenarios'])
    layout_ids = layout_return_browser_additions(plan['scenarios'])
    pass2_ids = layout_pass2_browser_additions(plan['scenarios'])
    changelog_ids = changelog_days_browser_addition(plan['scenarios'])
    activity_ids = retained_activity_browser_addition(plan['scenarios'])
    context_ids = context_degradation_browser_addition(plan['scenarios'])
    later_ids = (update_configuration_hold_browser_addition(plan['scenarios'])
                      | browser_additions_after_update_configuration_hold(plan['scenarios']))
    lifecycle_additions = [
        {'id': 'session-health-request-failure',
         'command': ['node', 'tests/web/session-health-browser.mjs', '--request-failure']},
        {'id': 'session-health-completed-runtime-fault',
         'command': ['node', 'tests/web/session-health-browser.mjs', '--completed-runtime-fault']},
    ]
    lifecycle_ids = {row['id'] for row in lifecycle_additions}
    assert [row for row in plan['scenarios'] if row['id'] in lifecycle_ids] == lifecycle_additions
    preceding = [row for row in plan['scenarios'] if row['id'] not in navigation_ids | client_addition_ids | retained_ids | appearance_ids | responsive_ids | notices_ids | lifecycle_ids | preview_ids | approval_ids | multiparty_ids | shared_room_ids | repair_ids | layout_ids | pass2_ids | changelog_ids | activity_ids | context_ids | later_ids]
    assert len(preceding) == len({row['id'] for row in preceding}) == 146
    assert len(plan['scenarios']) == len({row['id'] for row in plan['scenarios']}) == 151 + len(appearance_ids) + len(responsive_ids) + len(notices_ids) + len(preview_ids) + len(approval_ids) + len(multiparty_ids) + len(shared_room_ids) + len(lifecycle_ids) + len(repair_ids) + len(layout_ids) + len(pass2_ids) + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(later_ids)
    assert len(plan['scenarios']) == 146 + len(navigation_ids) + len(client_addition_ids) + len(retained_ids) + len(appearance_ids) + len(responsive_ids) + len(notices_ids) + len(preview_ids) + len(approval_ids) + len(multiparty_ids) + len(shared_room_ids) + len(lifecycle_ids) + len(repair_ids) + len(layout_ids) + len(pass2_ids) + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(later_ids)
    assert sum(row.get('cwd') == '.build/web-client' for row in preceding) == 14
    suggestion_ids = transcript_suggestion_browser_addition(plan['scenarios'])
    linked_ids = linked_instances_browser_addition(plan['scenarios'])
    ux_client_ids = accessible_ux_browser_additions(plan['scenarios']) - {'question-answer-host', 'external-question-text-host'}
    sidebar_ids = sidebar_preferences_browser_addition(plan['scenarios'])
    overflow_ids = (transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
                    | live_activity_provenance_browser_addition(plan['scenarios'])
                    | inline_mermaid_browser_addition(plan['scenarios'])
                    | dot_diagram_browser_addition(plan['scenarios'])
                    | composer_clipboard_paste_browser_addition(plan['scenarios'])
                    | accent_contrast_browser_addition(plan['scenarios'])
                    | canvas_reload_browser_addition(plan['scenarios'])
                    | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
                    | approval_truncation_browser_addition(plan['scenarios'])
                    | new_chat_default_browser_addition(plan['scenarios'])
                    | saved_chat_search_browser_addition(plan['scenarios'])
                    | chat_overview_agents_browser_addition(plan['scenarios'])
                    | interim_spacing_browser_addition(plan['scenarios'])
                    | side_chat_browser_addition(plan['scenarios']))
    update_settings_ids = consumer_update_settings_browser_additions(plan['scenarios'])
    assert sum(row.get('cwd') == '.build/web-client' for row in plan['scenarios']) == 17 + len(preview_ids) + len(appearance_ids) + len(responsive_ids) + len(notices_ids) + len(shared_room_ids) + len(repair_ids) + len(layout_ids) + len(pass2_ids) + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(suggestion_ids) + len(linked_ids) + len(queued_messages_browser_addition(plan['scenarios'])) + len(ux_client_ids) + len(sidebar_ids) + len(overflow_ids) + len(update_settings_ids)
    client_path = source_test('tests/input-status-browser.mjs').with_name('browser-checks.json')
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}
    assert proof['clientSelectionSha256'] == runner.digest(ROOT / 'components/web-client.source.json')
    sidebar_controls_browser_addition(plan['scenarios'], set(), current=True)
    for row in plan['scenarios']:
        for part in row['command']:
            if part.endswith('.mjs'):
                assert source_test(coverage_paths(part)).is_file(), (row['id'], part)
    mixed = next(row for row in plan['scenarios'] if row['id'] == 'configuration-recovery-components')
    assert mixed['cwd'] == '.build/web-client'
    assert mixed['command'] == ['node', '--test', 'tests/configuration-recovery.test.mjs',
                                '../../tests/web/configuration-recovery-observer.test.mjs']


LAYOUT_RETURN_IDS = ('composer-return', 'composer-return-mounted', 'shared-controls', 'conversation-error')


def layout_return_browser_additions(rows, readiness_scripts=()):
    """Require every new exact client owner before subtracting frozen coverage."""
    identities = set()
    for name in LAYOUT_RETURN_IDS:
        identities |= selected_client_browser_addition(rows, readiness_scripts, name, current=True)
    return identities


def test_layout_return_assembly_retains_prior_order_and_binds_all_new_owners():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    plan, proof = runner.load_plan(ROOT, host_path)
    assert layout_return_browser_additions(plan['scenarios']) == set(LAYOUT_RETURN_IDS)
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    for name in LAYOUT_RETURN_IDS:
        assert host['scenarioOrder'].count(name) == 1
    assert host['scenarioOrder'][host['scenarioOrder'].index('composer-primary-action') + 1:
                                 host['scenarioOrder'].index('surface-context')] == [
        'composer-return', 'composer-return-mounted']
    assert host['scenarioOrder'][host['scenarioOrder'].index('action-spacing') + 1] == 'shared-controls'
    assert host['scenarioOrder'][host['scenarioOrder'].index('session-health') + 1] == 'conversation-error'
    # Frozen prior inventory remains guarded by coverage_plan's exact owner checks
    # and unchanged historical command/environment/ordering assertions.
    assert not set(LAYOUT_RETURN_IDS) & {row['id'] for row in coverage_plan()['scenarios']}
    assert proof['browserLayout'] == 'separate-owners'


@pytest.mark.parametrize('name', LAYOUT_RETURN_IDS)
@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_layout_return_assembly_order_cannot_drop_or_repeat_new_client_rows(tmp_path, name, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].append(scenario(name, 'pass'))
    host_plan['scenarioOrder'].append(name)
    if fault == 'omitted': host_plan['scenarioOrder'].remove(name)
    else: host_plan['scenarioOrder'].append(name)
    host.write_text(json.dumps(host_plan))
    client.write_text(json.dumps(client_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


@pytest.mark.parametrize('name', LAYOUT_RETURN_IDS)
@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'renamed', 'command', 'environment', 'cwd', 'readiness'])
def test_layout_return_addition_rejects_missing_or_mutated_owner(name, fault):
    rows = current_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == name)
    readiness = set()
    if fault == 'missing': rows.remove(owner)
    elif fault == 'duplicate': rows.append(dict(owner))
    elif fault == 'renamed': owner['id'] += '-renamed'
    elif fault == 'command': owner['command'] = [*owner['command'], '--skip']
    elif fault == 'environment': owner['env'] = {}
    elif fault == 'cwd': owner['cwd'] = 'tests/web'
    else: readiness.add(owner['command'][1])
    with pytest.raises(AssertionError, match=name):
        layout_return_browser_additions(rows, readiness)


LAYOUT_PASS2_BROWSER_IDS = (
    'worktree-move', 'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus',
)


def layout_pass2_browser_additions(rows, readiness_scripts=()):
    """Validate all four exact selected-client owners before historical exclusion."""
    identities = set()
    for name in LAYOUT_PASS2_BROWSER_IDS:
        script = f'tests/{name}-browser.mjs'
        expected = {
            'id': name, 'command': ['node', script],
            'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'},
            'cwd': '.build/web-client',
        }
        if name == 'settings-action-spacing':
            expected['env']['AMPLIFIER_TEST_APPEARANCES'] = '{root}/tests/fixtures/appearance-cases.json'
        owners = [row for row in rows if row['id'] == name
                  or any(Path(part).name == Path(script).name for part in row['command'])]
        assert owners == [expected], f'{name}: expected one exact selected-client owner and environment'
        assert script not in readiness_scripts, f'{name}: duplicate readiness owner'
        identities.add(name)
    return identities


def layout_pass2_registry_rows():
    # Independent literal positive fixtures, not rows generated by the guard.
    # These describe registry composition only, never executed browser evidence.
    return [
        {'id': 'worktree-move', 'command': ['node', 'tests/worktree-move-browser.mjs'],
         'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/worktree-move'},
         'cwd': '.build/web-client'},
        {'id': 'work-hierarchy', 'command': ['node', 'tests/work-hierarchy-browser.mjs'],
         'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/work-hierarchy'},
         'cwd': '.build/web-client'},
        {'id': 'settings-action-spacing', 'command': ['node', 'tests/settings-action-spacing-browser.mjs'],
         'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/settings-action-spacing',
                 'AMPLIFIER_TEST_APPEARANCES': '{root}/tests/fixtures/appearance-cases.json'},
         'cwd': '.build/web-client'},
        {'id': 'settings-draft-focus', 'command': ['node', 'tests/settings-draft-focus-browser.mjs'],
         'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/settings-draft-focus'},
         'cwd': '.build/web-client'},
    ]


def test_layout_pass2_guard_requires_all_four_independent_fixture_owners():
    rows = layout_pass2_registry_rows()
    assert layout_pass2_browser_additions(rows) == {
        'worktree-move', 'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus'}
    for owner in rows:
        name = owner['id']
        with pytest.raises(AssertionError, match=name):
            layout_pass2_browser_additions([row for row in rows if row is not owner])
        with pytest.raises(AssertionError, match=name):
            layout_pass2_browser_additions(rows + [owner])
        with pytest.raises(AssertionError, match=name):
            layout_pass2_browser_additions(rows, {owner['command'][1]})


@pytest.mark.parametrize('name', LAYOUT_PASS2_BROWSER_IDS)
@pytest.mark.parametrize('fault', [
    'missing', 'duplicate', 'identical-duplicate', 'renamed', 'command',
    'extra-argument', 'environment', 'missing-environment', 'wrong-artifacts',
    'extra-environment', 'unified-root', 'cwd', 'missing-cwd', 'readiness',
    'host-script-duplicate',
])
def test_layout_pass2_addition_rejects_missing_or_mutated_owner_before_exclusion(monkeypatch, name, fault):
    plan = current_plan()
    rows = plan['scenarios']
    assert layout_pass2_browser_additions(rows) == set(LAYOUT_PASS2_BROWSER_IDS)
    owner = next(row for row in rows if row['id'] == name)
    readiness = set()
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': name + '-duplicate'})
    elif fault == 'identical-duplicate':
        rows.append(json.loads(json.dumps(owner)))
    elif fault == 'renamed':
        owner['id'] += '-renamed'
    elif fault == 'command':
        owner['command'][1] = 'tests/home-sidebar-browser.mjs'
    elif fault == 'extra-argument':
        owner['command'].append('--skip')
    elif fault == 'environment':
        owner['env'] = {}
    elif fault == 'missing-environment':
        owner.pop('env')
    elif fault == 'wrong-artifacts':
        owner['env']['AMPLIFIER_TEST_ARTIFACTS'] = '{root}/output/browser-checks/other'
    elif fault == 'extra-environment':
        owner['env']['UNEXPECTED'] = 'extra'
    elif fault == 'unified-root':
        owner['env']['AMPLIFIER_UNIFIED_ROOT'] = '{root}'
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    elif fault == 'missing-cwd':
        owner.pop('cwd')
    elif fault == 'readiness':
        readiness.add(owner['command'][1])
    else:
        rows.append({'id': name + '-host-duplicate',
                     'command': ['node', f'tests/web/{name}-browser.mjs']})
    with pytest.raises(AssertionError, match=name):
        layout_pass2_browser_additions(rows, readiness)
    if fault != 'readiness':
        # Exercise the historical reader itself: an IDs-only exclusion or an
        # allow-missing guard must not hide a missing, duplicated or changed row.
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match=name):
            coverage_plan()


@pytest.mark.parametrize('fault', ['missing-appearances', 'wrong-appearances'])
def test_settings_action_spacing_requires_exact_appearance_fixture_before_exclusion(monkeypatch, fault):
    plan = current_plan()
    assert layout_pass2_browser_additions(plan['scenarios']) == set(LAYOUT_PASS2_BROWSER_IDS)
    owner = next(row for row in plan['scenarios'] if row['id'] == 'settings-action-spacing')
    if fault == 'missing-appearances':
        owner['env'].pop('AMPLIFIER_TEST_APPEARANCES')
    else:
        owner['env']['AMPLIFIER_TEST_APPEARANCES'] = '{root}/components/web-client/tests/appearance-cases.json'
    with pytest.raises(AssertionError, match='settings-action-spacing'):
        layout_pass2_browser_additions(plan['scenarios'])
    monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
    with pytest.raises(AssertionError, match='settings-action-spacing'):
        coverage_plan()


def test_layout_pass2_assembly_retains_prior_order_and_binds_all_four_selected_owners():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    plan, proof = runner.load_plan(ROOT, host_path)
    identities = layout_pass2_browser_additions(plan['scenarios'])
    changelog_ids = changelog_days_browser_addition(plan['scenarios'])
    activity_ids = retained_activity_browser_addition(plan['scenarios'])
    context_ids = context_degradation_browser_addition(plan['scenarios'])
    later_ids = (update_configuration_hold_browser_addition(plan['scenarios'])
                      | browser_additions_after_update_configuration_hold(plan['scenarios']))
    assert identities == {
        'worktree-move', 'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus'}
    client_path = source_test('tests/worktree-move-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    expected = layout_pass2_registry_rows()
    for owner in expected:
        name = owner['id']
        script = owner['command'][1]
        def owns(row):
            return row['id'] == name or any(Path(part).name == Path(script).name for part in row['command'])
        assert not any(owns(row) for row in host['scenarios'])
        assert [row for row in client['scenarios'] if owns(row)] == [
            {key: value for key, value in owner.items() if key != 'cwd'}]
        assert [row for row in plan['scenarios'] if owns(row)] == [owner]
        assert host['scenarioOrder'].count(name) == 1
        assert (client_path.parent / Path(script).name).is_file()
    assert (ROOT / 'tests/fixtures/appearance-cases.json').is_file()
    # Keep the 25 preceding canonical registry rows in their original order.
    suggestion_ids = transcript_suggestion_browser_addition(plan['scenarios'])
    linked_ids = linked_instances_browser_addition(plan['scenarios'])
    queued_ids = queued_messages_browser_addition(plan['scenarios'])
    ux_ids = accessible_ux_browser_additions(plan['scenarios']) - {'question-answer-host', 'external-question-text-host'}
    sidebar_ids = sidebar_preferences_browser_addition(plan['scenarios'])
    overflow_ids = (transcript_overflow_lifecycle_browser_addition(plan['scenarios'])
                    | live_activity_provenance_browser_addition(plan['scenarios'])
                    | inline_mermaid_browser_addition(plan['scenarios'])
                    | dot_diagram_browser_addition(plan['scenarios'])
                    | composer_clipboard_paste_browser_addition(plan['scenarios'])
                    | accent_contrast_browser_addition(plan['scenarios'])
                    | canvas_reload_browser_addition(plan['scenarios'])
                    | retry_and_work_sync_boundary_browser_addition(plan['scenarios'])
                    | approval_truncation_browser_addition(plan['scenarios'])
                    | new_chat_default_browser_addition(plan['scenarios'])
                    | saved_chat_search_browser_addition(plan['scenarios'])
                    | chat_overview_agents_browser_addition(plan['scenarios'])
                    | interim_spacing_browser_addition(plan['scenarios'])
                    | side_chat_browser_addition(plan['scenarios']))
    update_settings_ids = consumer_update_settings_browser_additions(plan['scenarios'])
    preceding_client_ids = [row['id'] for row in client['scenarios'] if row['id'] not in identities | changelog_ids | activity_ids | context_ids | suggestion_ids | linked_ids | queued_ids | ux_ids | sidebar_ids | overflow_ids | update_settings_ids | {'attachment-preview'}]
    assert preceding_client_ids == [
        'shared-controls', 'composer-return-mounted', 'composer-return', 'conversation-error',
        'installation-repair', 'shared-room', 'shared-notices-motion', 'input-status',
        'action-spacing', 'sidebar-responsive', 'sidebar-controls', 'new-chat-recovery',
        'review-during-send', 'message-outbox', 'update-message-delivery', 'retained-update-recovery',
        'delivery-warning', 'legacy-outbox-notice', 'delivery-reconciliation', 'delivery-new-chat',
        'conversation-navigation', 'activity-feedback', 'chat-scroll-call-boundaries',
        'history-refresh', 'appearance-lifecycle',
    ]
    assert len(preceding_client_ids) == 25
    assert len(client['scenarios']) == 26 + len(identities) + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(suggestion_ids) + len(linked_ids) + len(queued_ids) + len(ux_ids) + len(sidebar_ids) + len(overflow_ids) + len(update_settings_ids)
    # Accepted f544781 host order includes worktree-move after assignment-adoption.
    # The other three guarded owners are additive to these exact 165 identities.
    new_ids = identities - {'worktree-move'}
    assert new_ids == {'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus'}
    preceding_order = '''
        agent-chat-navigation agent-chat-navigation-settings navigation-waiting
        context-inspector context-inspector-layout adaptive-work home-sidebar shared-landing
        focus-navigation diagram-navigation chat-shortcuts automation-hub peer-attribution
        device-pairing standard-ux-keyboard-reflow approval-layout approval-lifecycle
        standard-ux-connection-controls standard-ux-preferences standard-ux-privacy-effects
        standard-ux-voice-settings smart-tool-updates update-restart update-effects
        active-client-performance state-transport state-stream client-traffic demand
        scoped-navigation navigation-details-context sidebar-reading selected-context
        registry-validation empty-host appearance-lifecycle empty-host-fail-create
        empty-host-lost-create new-chat cross-workspace-handoff chat-reference
        draft-provider-refresh provider-selection provider-native immediate-direction
        draft-discovery-recovery sidebar-controls sidebar-responsive new-chat-recovery
        feedback feedback-followup composer-readiness dormant-controls composer-primary-action
        composer-return composer-return-mounted surface-context desktop-readiness
        memory-personalization publishing portability testing-settings settings installation-repair
        configuration-recovery-components configuration-recovery settings-completeness settings-drafts
        settings-collections settings-mobile workspace-starters theme-definitions appearance-startup
        appearance-library ready review-during-send question-transcript-fade question-resume
        execution-observability execution-inspection execution-actions delegate-work-stream
        tool-details tool-previews canonical-work interim-replies tool-outcomes navigation
        archive-feedback pin-retention pin-rapid-reorder workspace-shortcuts chat-title message-outbox
        update-message-delivery retained-update-recovery attachment-consumption attachment-experience
        message-delivery shared-notices-motion input-status action-spacing shared-controls
        delivery-warning legacy-outbox-notice delivery-reconciliation delivery-new-chat
        canvas-media inline-media-transition artifact-one-surface app-toolbar smart-tools
        mcp-recovery mcp-clients shell-components mobile-navigation cache-usage bundle
        markdown-composer multi-quote draft-switch draft-reload live-history conversation-navigation
        destination-history live-clients ownership canvas-dirty canvas-versions canvas-refresh
        canvas-refresh-catchup canvas-apps canvas-drawing session-health conversation-error
        session-health-context-limit session-health-context-limit-active-worker
        session-health-request-failure session-health-completed-runtime-fault session-health-module-failure
        activity-feedback capacity request-cancellation coordination shared-work connectors
        test-environments assignment-adoption worktree-move access-mode storage-cleanup-settings model-capacity-settings
        compact-composer composer-panel-ownership peer-preview peer-preview-header peer-preview-focus
        canvas-chrome canvas-close chat-scroll-call-boundaries semantic-settings history-refresh
        voice-work-message external-multiparty shared-room
    '''.split()
    assert len(preceding_order) == len(set(preceding_order)) == 165
    active_preceding_order = [name for name in preceding_order if name != 'desktop-readiness']
    assert len(active_preceding_order) == 164
    assert 'desktop-readiness' not in host['scenarioOrder']
    assert [name for name in host['scenarioOrder'] if name not in new_ids | changelog_ids | activity_ids | context_ids | later_ids | {'external-approval', 'attachment-preview'}] == active_preceding_order
    # Preserve the prior spacing/hierarchy placements independently of where the
    # newly validated draft-focus journey is inserted into the host order.
    before_focus = [name for name in host['scenarioOrder'] if name not in changelog_ids | activity_ids | context_ids | later_ids | {'settings-draft-focus', 'external-approval', 'attachment-preview'}]
    assert before_focus[before_focus.index('shared-controls') + 1:
                        before_focus.index('delivery-warning')] == ['settings-action-spacing']
    assert before_focus[-2:] == ['shared-room', 'work-hierarchy']
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert len(plan['scenarios']) == len(host['scenarioOrder']) == 164 + len(new_ids) + 2 + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(later_ids) == 169 + len(changelog_ids) + len(activity_ids) + len(context_ids) + len(later_ids)
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}
    assert proof['clientSelectionSha256'] == runner.digest(ROOT / 'components/web-client.source.json')
    assert not identities & {row['id'] for row in coverage_plan()['scenarios']}


@pytest.mark.parametrize('name', LAYOUT_PASS2_BROWSER_IDS)
@pytest.mark.parametrize('fault', ['omitted', 'duplicated'])
def test_layout_pass2_assembly_order_cannot_drop_or_repeat_new_client_rows(tmp_path, name, fault):
    host, client, _ = owned_registry_fixture(tmp_path)
    host_plan = json.loads(host.read_text())
    client_plan = json.loads(client.read_text())
    client_plan['scenarios'].extend(
        {key: value for key, value in row.items() if key != 'cwd'}
        for row in layout_pass2_registry_rows())
    host_plan['scenarioOrder'].extend([
        'worktree-move', 'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus'])
    host.write_text(json.dumps(host_plan))
    client.write_text(json.dumps(client_plan))
    plan, _ = runner.load_plan(tmp_path, host)
    assert layout_pass2_browser_additions(plan['scenarios']) == {
        'worktree-move', 'work-hierarchy', 'settings-action-spacing', 'settings-draft-focus'}
    if fault == 'omitted':
        host_plan['scenarioOrder'].remove(name)
    else:
        host_plan['scenarioOrder'].append(name)
    host.write_text(json.dumps(host_plan))
    with pytest.raises(ValueError, match='each owned scenario exactly once'):
        runner.load_plan(tmp_path, host)


def installation_repair_browser_addition(rows, readiness_scripts=()):
    """Validate the accepted client owner before subtracting frozen inventories."""
    script = 'tests/installation-repair-browser.mjs'
    expected = {
        'id': 'installation-repair',
        'command': ['node', script],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/installation-repair'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or script in row['command']]
    assert owners == [expected], 'installation-repair: expected one exact selected-client owner'
    assert script not in readiness_scripts
    return {expected['id']}


def retained_update_recovery_browser_addition(rows):
    """The retained-only mode is additive, not a second ordinary delivery run."""
    expected = {
        'id': 'retained-update-recovery',
        'command': ['node', 'tests/update-message-delivery-browser.mjs', '--retained-recovery-only'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/retained-update-recovery'},
        'cwd': '.build/web-client',
    }
    owners = [row for row in rows if row['id'] == expected['id']
              or '--retained-recovery-only' in row['command']]
    assert owners == [expected], 'retained-update-recovery: expected one exact selected-client mode'
    return {expected['id']}


def test_retained_update_recovery_is_composed_once_without_replacing_ordinary_delivery():
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test('tests/update-message-delivery-browser.mjs').with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    name = 'retained-update-recovery'
    assert not any(row['id'] == name or '--retained-recovery-only' in row['command']
                   for row in host['scenarios'])
    assert host['scenarioOrder'].count(name) == 1
    index = host['scenarioOrder'].index(name)
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'update-message-delivery', name, 'attachment-consumption']
    plan, proof = runner.load_plan(ROOT, host_path)
    retained_update_recovery_browser_addition(plan['scenarios'])
    selected = next(row for row in client['scenarios'] if row['id'] == name)
    assert next(row for row in plan['scenarios'] if row['id'] == name) == {
        **selected, 'cwd': '.build/web-client'}
    ordinary = next(row for row in plan['scenarios'] if row['id'] == 'update-message-delivery')
    assert ordinary == {
        'id': 'update-message-delivery', 'command': ['node', 'tests/update-message-delivery-browser.mjs'],
        'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-message-delivery'},
        'cwd': '.build/web-client'}
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'mode', 'artifacts', 'cwd'])
def test_retained_update_recovery_rejects_changed_or_duplicate_mode(fault):
    rows = current_plan()['scenarios']
    owner = next(row for row in rows if row['id'] == 'retained-update-recovery')
    if fault == 'missing':
        rows.remove(owner)
    elif fault == 'duplicate':
        rows.append({**owner, 'id': 'other-retained-mode'})
    elif fault == 'mode':
        owner['command'] = owner['command'][:-1]
    elif fault == 'artifacts':
        owner['env'] = {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/update-message-delivery'}
    else:
        owner['cwd'] = 'tests/web'
    with pytest.raises(AssertionError, match='retained-update-recovery'):
        retained_update_recovery_browser_addition(rows)


@pytest.mark.parametrize('name', ['input-status', 'action-spacing'])
def test_input_status_and_action_spacing_are_composed_once_from_selected_client_owners(name):
    script = f'tests/{name}-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': f'{{root}}/output/browser-checks/{name}'}}
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test(script).with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    def owns(row):
        return row['id'] == name or any(Path(part).name == Path(script).name for part in row['command'])
    assert [row for row in host['scenarios'] if owns(row)] == []
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count(name) == 1
    plan, proof = runner.load_plan(ROOT, host_path)
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}


@pytest.mark.parametrize('fault', ['missing', 'duplicate', 'renamed', 'command', 'environment', 'cwd', 'readiness'])
def test_changelog_days_is_validated_before_historical_coverage_exclusion(monkeypatch, fault):
    plan = current_plan()
    assert changelog_days_browser_addition(plan['scenarios']) == {'changelog-days'}
    owner = next(row for row in plan['scenarios'] if row['id'] == 'changelog-days')
    readiness = set()
    if fault == 'missing':
        plan['scenarios'].remove(owner)
    elif fault == 'duplicate':
        plan['scenarios'].append({**owner})
    elif fault == 'renamed':
        owner['id'] = 'renamed-changelog'
    elif fault == 'command':
        owner['command'].append('--unexpected')
    elif fault == 'environment':
        owner['env'] = {}
    elif fault == 'cwd':
        owner['cwd'] = 'tests/web'
    else:
        readiness.add('tests/changelog-days-browser.mjs')
    with pytest.raises(AssertionError, match='changelog-days'):
        changelog_days_browser_addition(plan['scenarios'], readiness)
    if fault != 'readiness':
        monkeypatch.setattr(sys.modules[__name__], 'current_plan', lambda: plan)
        with pytest.raises(AssertionError, match='changelog-days'):
            coverage_plan()


def test_legacy_outbox_notice_is_composed_once_from_selected_client_owner():
    name = 'legacy-outbox-notice'
    script = 'tests/legacy-outbox-notice-browser.mjs'
    expected = {'id': name, 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/legacy-outbox-notice'}}
    host_path = ROOT / 'tests/web/browser-checks.json'
    host = json.loads(host_path.read_text())
    client_path = source_test(script).with_name('browser-checks.json')
    client = json.loads(client_path.read_text())
    # The selected client remains the sole command/env owner; Unified only
    # places its ID in the composed order, never creates a duplicate journey.
    def owns(row):
        return row['id'] == name or any(Path(part).name == Path(script).name for part in row['command'])
    assert [row for row in host['scenarios'] if owns(row)] == []
    assert [row for row in client['scenarios'] if owns(row)] == [expected]
    assert host['scenarioOrder'].count(name) == 1
    index = host['scenarioOrder'].index(name)
    assert host['scenarioOrder'][index - 1:index + 2] == [
        'delivery-warning', name, 'delivery-reconciliation']
    plan, proof = runner.load_plan(ROOT, host_path)
    assert [row['id'] for row in plan['scenarios']] == host['scenarioOrder']
    assert [row for row in plan['scenarios'] if owns(row)] == [{**expected, 'cwd': '.build/web-client'}]
    assert proof['registrySha256'] == {'unified': runner.digest(host_path), 'client': runner.digest(client_path)}


def external_approval_browser_addition(rows, readiness_scripts=()):
    script = 'tests/web/external-approval-browser.mjs'
    expected = {'id': 'external-approval', 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_PYTHON': '{root}/.venv/bin/python',
                        'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/external-approval'}}
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'external-approval: expected one exact host owner'
    assert coverage_paths(script) not in readiness_scripts, 'external-approval: duplicate readiness owner'
    return {expected['id']}


def test_external_approval_journey_has_one_host_owner():
    plan = current_plan()
    assert external_approval_browser_addition(plan['scenarios']) == {'external-approval'}
    owner = next(row for row in plan['scenarios'] if row['id'] == 'external-approval')
    assert (ROOT / owner['command'][1]).is_file()
    with pytest.raises(AssertionError, match='host owner'):
        external_approval_browser_addition([{**owner, 'cwd': '.build/web-client'}])


def attachment_preview_browser_addition(rows, readiness_scripts=()):
    # Accepted client #71 is inherited by the current approval-card successor.
    # Keep its browser coverage in the composed delivery, without copying it.
    script = 'tests/attachment-preview-browser.mjs'
    expected = {'id': 'attachment-preview', 'command': ['node', script],
                'env': {'AMPLIFIER_TEST_ARTIFACTS': '{root}/output/browser-checks/attachment-preview'},
                'cwd': '.build/web-client'}
    owners = [row for row in rows if row['id'] == expected['id']
              or any(Path(part).name == Path(script).name for part in row['command'])]
    assert owners == [expected], 'attachment-preview: expected one exact client owner'
    assert coverage_paths(script) not in readiness_scripts, 'attachment-preview: duplicate readiness owner'
    return {expected['id']}


def test_amplifier_reach_crosswalk_preserves_frozen_ux_and_updates_current_scope():
    inventory = json.loads((ROOT / 'tests/web/standard-ux-inventory.json').read_text())
    assert inventory['status'] == 'frozen-v1'
    policy = json.loads((ROOT / 'tests/web/standard-ux-completion-policy.json').read_text())
    screen, = [row for row in policy['scopeDispositions'] if row['workflow'] == 'voice.screen']
    assert screen['disposition'] == 'ordinary-composer-view-only-sharing'
    ledger = json.loads((ROOT / 'tests/web/standard-ux-inventory-deltas.json').read_text())
    delta, = [row for row in ledger['changes'] if row['id'] == 'delta.amplifier-reach-computers']
    assert delta['retiredBrowserScenarios'] == ['desktop-readiness']
    assert {row['id'] for row in delta['workflowsAdded']} == {
        'computers.select', 'computers.work', 'computers.setup'}
    assert delta['preservedWorkflowOutcomes'] == {'voice.screen': [0, 1, 2, 3]}
    assert source_test('tests/computers-host-browser.mjs').is_file()
    assert source_test('tests/computers.test.mjs').is_file()
