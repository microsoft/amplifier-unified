"""Automated drift-detection tests for settings catalog, navigation hierarchy, and action coverage."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from amplifier_web import settings_navigation as nav
from amplifier_web.client_preferences import CATALOG_CONTROL_KEYS, PREFERENCE_SPECS
from amplifier_web.service import AppService

# Exact shipped client titles for targets outside Settings.
NON_SETTINGS_LABELS = {
    'memory': ('Memory & past work', ['Chat', 'Advanced', 'Memory & past work']),
    'chat-models': ('Model & tools', ['Chat', 'Advanced', 'Model & tools']),
    'chat-advanced': ('Advanced', ['Chat', 'Advanced']),
    'session-details': ('Chat info', ['Chat', 'Chat info']),
    'canvas-outputs': ('Outputs & review', ['Canvas', 'Chat overview', 'Outputs & review']),
    'canvas-publishing': ('Publishing', ['Canvas', 'Chat overview', 'Publishing']),
}
# Bounded overviews carry settingsUI on every read (20k budget for the whole overview).
SETTINGS_STATE_BUDGET = 5_000


def _shipped_catalog() -> dict:
    return json.loads(nav.CATALOG_PATH.read_text(encoding='utf-8'))


def _shipped_build() -> dict:
    return json.loads(nav.BUILD_PATH.read_text(encoding='utf-8'))


def _shipped_app_bundle() -> str:
    bundles = sorted((nav.CATALOG_PATH.parent / 'assets').glob('app-*.js'))
    assert bundles, 'shipped app bundle is missing'
    return '\n'.join(path.read_text(encoding='utf-8') for path in bundles)


@pytest.fixture
async def registered_actions(tmp_path):
    service = AppService(tmp_path / 'data', workspace=tmp_path)
    try:
        yield {item['name'] for item in service.get_actions()}
    finally:
        await service.close()


def test_global_pages_match_shipped_settings_catalog_exactly():
    """GLOBAL_PAGES must stay 1:1 synchronized with shipped settings-catalog.json pages."""
    raw = _shipped_catalog()
    shipped_page_ids = [
        page['id']
        for category in raw['categories']
        for page in category['pages']
    ]
    assert set(nav.GLOBAL_PAGES) == set(shipped_page_ids), (
        f'GLOBAL_PAGES drift detected! '
        f'missing_from_global={sorted(set(shipped_page_ids) - set(nav.GLOBAL_PAGES))}, '
        f'extra_in_global={sorted(set(nav.GLOBAL_PAGES) - set(shipped_page_ids))}'
    )
    assert len(nav.GLOBAL_PAGES) == len(shipped_page_ids)


def test_settings_catalog_and_settings_ui_expose_exact_grouped_hierarchy_and_breadcrumbs():
    """Both /settings/catalog and settingsUI must expose exact shipped categories, parent breadcrumbs, and non-Settings targets."""
    raw = _shipped_catalog()
    build = _shipped_build()
    nav._load_catalog.cache_clear()

    catalog = nav.settings_catalog()
    ui = nav.settings_state({})

    # Categories and page order/titles match settings-catalog.json 1:1.
    expected_categories = [
        {
            'id': cat['id'],
            'title': cat['title'],
            'pages': [(p['id'], p['title'], p.get('parent')) for p in cat['pages']],
        }
        for cat in raw['categories']
    ]
    actual_catalog_cats = [
        {
            'id': cat['id'],
            'title': cat['title'],
            'pages': [(p['id'], p['title'], p.get('parent')) for p in cat['pages']],
        }
        for cat in catalog['categories']
    ]
    assert actual_catalog_cats == expected_categories
    assert catalog['advancedGroups'] == raw['advancedGroups']

    # settingsUI carries one compact page list with category/parent metadata only.
    assert [(p['id'], p['title'], p.get('category'), p.get('parent')) for p in ui['pages']] == [
        (p['id'], p['title'], cat['title'], p.get('parent'))
        for cat in raw['categories'] for p in cat['pages']
    ]
    assert not {'categories', 'pageDetails', 'advancedGroups', 'navigationTargets'} & set(ui)
    assert ui['chatPages'] == nav.CHAT_PAGES

    # Parent/tab hierarchy is reflected accurately in breadcrumbs (never flat legacy labels).
    by_id = {entry['id']: entry for entry in catalog['entries']}
    assert by_id['testing']['breadcrumbs'] == ['Settings', 'Connected apps', 'Advanced', 'Environments']
    assert 'Testing & resources' not in json.dumps(catalog)
    assert 'Testing & resources' not in json.dumps(ui)
    assert by_id['workspace-starters']['breadcrumbs'] == ['Settings', 'General', 'Workspaces', 'Workspace starters']
    assert by_id['linked-instances']['breadcrumbs'] == ['Settings', 'Computers & connections', 'Computers', 'Linked instances']
    assert by_id['access-approvals']['breadcrumbs'] == ['Settings', 'Privacy & data', 'Privacy & files', 'App default for access & approvals']

    # Active page breadcrumbs update cleanly in settingsUI (including legacy redirect pages).
    ui_testing = nav.settings_state({'view': {'panel': 'settings', 'settingsExpanded': ['testing']}})
    assert ui_testing['page'] == 'testing'
    assert ui_testing['breadcrumbs'] == ['Settings', 'Connected apps', 'Advanced', 'Environments']
    ui_legacy = nav.settings_state({'view': {'panel': 'settings', 'settingsExpanded': ['desktop']}})
    assert ui_legacy['page'] == 'computers'
    assert ui_legacy['breadcrumbs'] == ['Settings', 'Computers & connections', 'Computers']

    # Non-Settings targets use the shipped client titles verbatim.
    assert {t['id']: (t['label'], t['breadcrumbs']) for t in catalog['navigationTargets']} == NON_SETTINGS_LABELS
    for tid, (label, crumbs) in NON_SETTINGS_LABELS.items():
        assert (by_id[tid]['label'], by_id[tid]['breadcrumbs']) == (label, crumbs)
    fallback = {row['id']: row for row in nav._fallback_entries()}
    for tid, (label, crumbs) in NON_SETTINGS_LABELS.items():
        assert (fallback[tid]['label'], fallback[tid]['breadcrumbs']) == (label, crumbs)

    # Versioned staleness/reconciliation metadata states what it actually compared.
    payload = catalog['reconciliation']
    assert payload['status'] == 'synchronized'
    assert payload['stale'] is False
    assert payload['coverage'] == 'settings_page_ids'
    assert payload['source'] == 'client'
    assert payload['catalogVersion'] == raw['version']
    assert payload['clientBuildVersion'] == build['version']
    assert payload['clientBuildId'] == build['id']
    assert payload['missingFromGlobalPages'] == []
    assert payload['extraInGlobalPages'] == []
    assert ui['reconciliation'] == {'status': 'synchronized', 'stale': False, 'coverage': 'settings_page_ids'}
    assert ui['catalogRevision'] == catalog['revision']


def test_settings_state_stays_within_the_bounded_overview_budget():
    nav._load_catalog.cache_clear()
    for page in nav.GLOBAL_PAGES:
        state = {'view': {'panel': 'settings', 'settingsExpanded': [page], 'setupJourney': 'manual'}}
        assert len(json.dumps(nav.settings_state(state), ensure_ascii=False)) < SETTINGS_STATE_BUDGET, page


def test_shipped_and_fallback_catalogs_have_complete_honest_action_coverage(registered_actions):
    """Every side is a registered action or a justification that hides no registered action."""
    nav._load_catalog.cache_clear()
    for label, entries in (('client', nav.settings_catalog()['entries']), ('fallback', nav._fallback_entries())):
        assert nav.action_coverage_violations(entries, registered_actions) == [], label


def test_coverage_validator_rejects_broken_fixtures(registered_actions):
    justified = {'write': {'code': 'no-writes', 'reason': 'This surface has no direct writes.'}}

    def entry(reason=None, **changes):
        value = {'id': 'x', 'readActions': ['history.list'], 'writeActions': [],
                 'emptyActionJustifications': justified}
        if reason is not None:
            value['emptyActionJustifications'] = {'write': {'code': 'gap', 'reason': reason}}
        return {**value, **changes}

    assert nav.action_coverage_violations([entry()], registered_actions) == []
    cases = [
        (entry(emptyActionJustifications={}), 'missing justification'),
        (entry(emptyActionJustifications={'write': {'code': 'gap', 'reason': 'short'}}), 'missing justification'),
        (entry(writeActions=['history.invented']), 'unregistered action: history.invented'),
        (entry('Limits are updated via modelCapacity.set.'), 'justification cites registered action: modelCapacity.set'),
        (entry('Automations are changed by schedule.* actions.'), 'justification cites registered action: schedule.*'),
    ]
    for broken, problem in cases:
        assert nav.action_coverage_violations([broken], registered_actions) == [('x', 'write', problem)]


def test_preference_specs_match_shipped_client_storage_contract():
    """Keys, fields, enums, ranges and defaults are the shipped client's, not invented."""
    layout = 'amplifier.chat.layout.v1'
    starts = ('layout', 'open', 'closed')
    assert {
        key: (spec['storageKey'], spec.get('storageField'),
              spec['values'] if spec['type'] == 'enum' else (spec['minimum'], spec['maximum']), spec['default'])
        for key, spec in PREFERENCE_SPECS.items()
    } == {
        'enterReturnKey': ('amplifier.composer.returnKey.v1', None, ('automatic', 'newline', 'send'), 'automatic'),
        'sendScrollBehavior': ('amplifier.chat.sendScroll.v1', None, ('pin', 'follow'), 'pin'),
        'chatWidth': (layout, 'widthMode', ('fixed', 'percentage', 'full'), 'fixed'),
        'chatWidthPercent': (layout, 'percentage', (50, 100), 100),
        'chatWidthPixels': (layout, 'width', (480, 2400), 960),
        'navigationStarts': (layout, 'navigation', starts, 'layout'),
        'canvasStarts': (layout, 'canvas', starts, 'layout'),
        'dictationVisibility': ('amplifier.dictation.visibility', None, ('auto', 'show', 'hide'), 'auto'),
    }
    bundle = _shipped_app_bundle()
    for spec in PREFERENCE_SPECS.values():
        assert spec['storageKey'] in bundle
    # amplifier.chat.return.v1 is the client's reading position, not the Return key.
    assert 'amplifier.chat.return.v1' not in {spec['storageKey'] for spec in PREFERENCE_SPECS.values()}
    assert '{widthMode:"fixed",width:960,percentage:100,navigation:"layout",canvas:"layout"}' in bundle

    # Every shipped browser-local control without its own actions is bridged.
    unbridged = {
        row['id'] for row in nav.settings_catalog()['entries']
        if row.get('storage') == 'This browser' and not (row['readActions'] and row['writeActions'])
    }
    assert unbridged == set()
    shipped_ids = {row['id'] for row in nav.settings_catalog()['entries']}
    assert set(CATALOG_CONTROL_KEYS) <= shipped_ids


def test_client_declared_actions_are_not_overwritten_by_the_bridge(tmp_path, monkeypatch):
    file = tmp_path / 'settings-catalog.json'
    file.write_text(json.dumps({'categories': [{'id': 'general', 'title': 'General', 'pages': [{
        'id': 'chat-input', 'title': 'Chat & input', 'readActions': ['providers.list'],
        'writeActions': ['providers.save'], 'sections': [{'title': 'Writing', 'controls': [
            {'label': 'Enter / Return key', 'storage': 'Account',
             'readActions': ['account.read'], 'writeActions': ['account.write']},
            {'label': 'When sending a message', 'readActions': ['account.read'], 'writeActions': []},
        ]}]}]}]}), encoding='utf-8')
    monkeypatch.setattr(nav, 'CATALOG_PATH', file)
    by_id = {row['id']: row for row in nav.settings_catalog()['entries']}
    declared = by_id['chat-input.enter-return-key']
    assert (declared['readActions'], declared['writeActions']) == (['account.read'], ['account.write'])
    assert declared['storage'] == 'Account' and 'preferenceKeys' not in declared
    partial = by_id['chat-input.when-sending-a-message']
    assert (partial['readActions'], partial['writeActions']) == (['account.read'], ['client.preferences.update'])


def test_drift_detection_flags_unjustified_empty_actions_and_global_page_drift(tmp_path, monkeypatch):
    """Negative control: introducing an unknown page or unjustified empty control must be caught by reconciliation and drift checks."""
    drifted_file = tmp_path / 'settings-catalog.json'
    drifted_file.write_text(json.dumps({
        'version': 99,
        'categories': [{
            'id': 'general',
            'title': 'General',
            'pages': [{
                'id': 'brand-new-unregistered-page',
                'title': 'Brand new page',
                'scope': 'app',
                'readActions': [],
                'writeActions': [],
                'sections': [{
                    'title': 'Controls',
                    'controls': [{
                        'label': 'Unjustified mystery switch',
                        'readActions': [],
                        'writeActions': [],
                    }],
                }],
            }],
        }],
    }), encoding='utf-8')
    monkeypatch.setattr(nav, 'CATALOG_PATH', drifted_file)
    nav._load_catalog.cache_clear()

    catalog = nav.settings_catalog()
    rec = catalog['reconciliation']
    assert rec['stale'] is True
    assert rec['status'] == 'drifted'
    assert 'brand-new-unregistered-page' in rec['missingFromGlobalPages']
    assert rec['extraInGlobalPages'], 'drifted catalog should report GLOBAL_PAGES not present in catalog'

    by_id = {row['id']: row for row in catalog['entries']}
    unjustified = by_id['brand-new-unregistered-page.unjustified-mystery-switch']
    assert unjustified['readActions'] == []
    assert unjustified['writeActions'] == []
    assert 'emptyActionJustifications' not in unjustified


def test_tab_field_is_reflected_in_breadcrumbs_when_present(tmp_path, monkeypatch):
    """Parent and tab hierarchy fields in settings-catalog.json propagate into breadcrumbs and settingsUI."""
    tabbed_file = tmp_path / 'settings-catalog.json'
    tabbed_file.write_text(json.dumps({
        'version': 2,
        'categories': [{
            'id': 'appearance-cat',
            'title': 'Appearance & notifications',
            'pages': [
                {
                    'id': 'appearance',
                    'title': 'Appearance',
                    'scope': 'Global profile',
                    'readActions': ['appearance.preferences.read'],
                    'writeActions': ['appearance.preferences.update'],
                    'sections': [],
                },
                {
                    'id': 'notifications',
                    'title': 'Notifications',
                    'parent': 'appearance',
                    'tab': 'Sounds',
                    'scope': 'app',
                    'readActions': ['notifications.get'],
                    'writeActions': ['notifications.save'],
                    'sections': [],
                },
            ],
        }],
    }), encoding='utf-8')
    monkeypatch.setattr(nav, 'CATALOG_PATH', tabbed_file)
    nav._load_catalog.cache_clear()

    catalog = nav.settings_catalog()
    by_id = {row['id']: row for row in catalog['entries']}
    assert by_id['notifications']['breadcrumbs'] == ['Settings', 'Appearance & notifications', 'Appearance', 'Notifications', 'Sounds']
    assert by_id['notifications']['tab'] == 'Sounds'

    ui = nav.settings_state({'view': {'panel': 'settings', 'settingsExpanded': ['notifications']}})
    assert ui['breadcrumbs'] == ['Settings', 'Appearance & notifications', 'Appearance', 'Notifications', 'Sounds']
