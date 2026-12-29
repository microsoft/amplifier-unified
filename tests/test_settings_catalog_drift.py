"""Automated drift-detection tests for settings catalog, navigation hierarchy, and action coverage."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from amplifier_web import settings_navigation as nav
from amplifier_web.service import AppService


def _shipped_catalog() -> dict:
    return json.loads(nav.CATALOG_PATH.read_text(encoding='utf-8'))


def _shipped_build() -> dict:
    return json.loads(nav.BUILD_PATH.read_text(encoding='utf-8'))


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
    actual_ui_cats = [
        {
            'id': cat['id'],
            'title': cat['title'],
            'pages': [(p['id'], p['title'], p.get('parent')) for p in cat['pages']],
        }
        for cat in ui['categories']
    ]
    assert actual_catalog_cats == expected_categories
    assert actual_ui_cats == expected_categories
    assert catalog['advancedGroups'] == raw['advancedGroups']
    assert ui['advancedGroups'] == raw['advancedGroups']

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

    # Non-Settings navigation targets are exposed on both /settings/catalog and settingsUI.
    expected_target_ids = {'memory', 'chat-models', 'chat-advanced', 'session-details', 'canvas-outputs', 'canvas-publishing'}
    assert {t['id'] for t in catalog['navigationTargets']} == expected_target_ids
    assert {t['id'] for t in ui['navigationTargets']} == expected_target_ids
    for tid in expected_target_ids:
        assert tid in by_id
        assert by_id[tid]['breadcrumbs'][0] in {'Chat options', 'Canvas'}

    # Versioned staleness/reconciliation metadata matches shipped catalog & build.json.
    for payload in (catalog['reconciliation'], ui['reconciliation']):
        assert payload['status'] == 'synchronized'
        assert payload['stale'] is False
        assert payload['source'] == 'client'
        assert payload['catalogVersion'] == raw['version']
        assert payload['clientBuildVersion'] == build['version']
        assert payload['clientBuildId'] == build['id']
        assert payload['missingFromGlobalPages'] == []
        assert payload['extraInGlobalPages'] == []
    assert ui['catalogRevision'] == catalog['revision']
    assert ui['catalogVersion'] == raw['version']


def test_every_catalog_entry_has_actions_or_explicit_structured_justification():
    """No /settings/catalog entry may omit readActions or writeActions without an explicit structured justification."""
    nav._load_catalog.cache_clear()
    catalog = nav.settings_catalog()
    violations = []
    for entry in catalog['entries']:
        justifications = entry.get('emptyActionJustifications') or {}
        for side, field in (('read', 'readActions'), ('write', 'writeActions')):
            actions = entry.get(field)
            if not actions:
                item = justifications.get(side)
                if not (
                    isinstance(item, dict)
                    and isinstance(item.get('code'), str) and item['code'].strip()
                    and isinstance(item.get('reason'), str) and len(item['reason'].strip()) >= 12
                ):
                    violations.append((entry['id'], side, item))
    assert violations == [], f'Unjustified empty readActions/writeActions entries: {violations}'


def test_all_advertised_catalog_actions_exist_in_app_service(tmp_path):
    """Every readAction/writeAction advertised by /settings/catalog (and fallback) must exist in AppService.get_actions()."""
    service = AppService(tmp_path / 'data')
    registered = {item['name'] for item in service.get_actions()}
    nav._load_catalog.cache_clear()

    for label, entries in (('client', nav.settings_catalog()['entries']), ('fallback', nav._fallback_entries())):
        missing = [
            (entry['id'], action)
            for entry in entries
            for action in (*entry.get('readActions', []), *entry.get('writeActions', []))
            if action not in registered
        ]
        assert missing == [], f'Unknown actions advertised in {label} catalog: {missing}'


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
