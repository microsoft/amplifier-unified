"""Discover client-owned Settings labels, live grouped hierarchy, and supported deep links."""
import copy
from functools import lru_cache
import hashlib
import json
from pathlib import Path

from .client_preferences import CATALOG_CONTROL_KEYS as CLIENT_PREFERENCE_CONTROLS
from .client_preferences import preference_catalog_metadata

CATALOG_PATH = Path(__file__).parent / 'static' / 'settings-catalog.json'
BUILD_PATH = Path(__file__).parent / 'static' / 'build.json'

# Canonical host-level action-gap justifications for catalog entries whose
# readActions or writeActions are intentionally empty. Any entry with empty
# readActions or writeActions MUST carry a structured justification object
# ({code, reason, scope, ...}) — drift tests enforce that no entry omits
# readActions/writeActions without one.
_HOST_CONTROL_ACTION_OVERRIDES: dict[str, dict[str, object]] = {
    # Browser-local controls operable via the host-side client.preferences.* bridge.
    control_id: {
        'readActions': ['client.preferences.read'],
        'writeActions': ['client.preferences.update'],
        'preferenceKeys': list(keys),
        'storage': 'This browser',
        'scope': 'This browser',
    }
    for control_id, keys in CLIENT_PREFERENCE_CONTROLS.items()
}

# Explicit, structured justifications keyed by entry ID for entries where
# readActions and/or writeActions remain intentionally empty.
_EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS: dict[str, dict[str, dict[str, str]]] = {
    'overview': {
        'read': {
            'code': 'navigation-landing-page',
            'reason': 'Settings overview is an alias landing surface for AI connections; use ai-connections actions (providers.list, routing.list) to read connections.',
        },
        'write': {
            'code': 'navigation-landing-page',
            'reason': 'Settings overview performs no direct mutations; manage connections through ai-connections actions.',
        },
    },
    'workspaces.default-workspace-folder': {
        'read': {
            'code': 'state-snapshot-read',
            'reason': 'Current default workspace folder is exposed passively in get_state (workspaceDefaults / settings.workspace) without a dedicated read action.',
        },
    },
    'workspaces.show-folder-paths-in-the-sidebar': {
        'read': {
            'code': 'state-snapshot-read',
            'reason': 'Sidebar folder-path display preference is exposed passively in get_state (settings.workspaces) without a dedicated read action.',
        },
    },
    'automation': {
        'read': {
            'code': 'sub-surface-hub',
            'reason': 'Terminal & automation links to terminal.devices and schedule.list/schedule.overview workflows rather than a single read action.',
        },
        'write': {
            'code': 'sub-surface-hub',
            'reason': 'Terminal & automation delegates writes to terminal.prepare/terminal.revoke and schedule.* actions.',
        },
    },
    'automation.terminal-commands': {
        'read': {
            'code': 'interactive-surface-action-family',
            'reason': 'Terminal setup state is inspected via terminal.devices / interactive terminal setup flow.',
        },
        'write': {
            'code': 'interactive-surface-action-family',
            'reason': 'Terminal setup mutations require interactive terminal.prepare / terminal.revoke confirmation.',
        },
    },
    'automation.scheduled-automations': {
        'read': {
            'code': 'conversation-scoped-action-family',
            'reason': 'Scheduled automations are inspected via schedule.list / schedule.overview in the active conversation context.',
        },
        'write': {
            'code': 'conversation-scoped-action-family',
            'reason': 'Scheduled automations are created and modified via schedule.create / schedule.update in conversation context.',
        },
    },
    'install-app': {
        'read': {
            'code': 'os-installer-surface',
            'reason': 'App installation status and OS installer instructions are rendered directly in the Settings UI without a host read action.',
        },
        'write': {
            'code': 'os-installer-surface',
            'reason': 'Installing the desktop/OS app is a user-initiated platform installer flow, not an agent-invocable mutation.',
        },
    },
    'install-app.install-amplifier': {
        'read': {
            'code': 'os-installer-surface',
            'reason': 'Installer guidance is static/platform-detected in the UI without a dedicated read action.',
        },
        'write': {
            'code': 'os-installer-surface',
            'reason': 'OS app installation must be launched directly by the user.',
        },
    },
    'smart-tools.installed-smart-tools': {
        'read': {
            'code': 'page-catalog-read',
            'reason': 'Installed Smart Tools are returned by the parent page read action smartTools.catalog.',
        },
    },
    'smart-tools.mcp-connections': {
        'read': {
            'code': 'page-catalog-read',
            'reason': 'MCP connection entries are returned by the parent page read action smartTools.catalog.',
        },
    },
    'advanced': {
        'read': {
            'code': 'navigation-hub',
            'reason': 'Advanced is a grouped index of advanced settings pages; read individual child pages through their own actions.',
        },
        'write': {
            'code': 'navigation-hub',
            'reason': 'Advanced is a navigation hub with no direct write mutation of its own.',
        },
    },
    'advanced.advanced': {
        'read': {
            'code': 'navigation-hub',
            'reason': 'Advanced index control navigates to child pages; it has no direct read payload.',
        },
        'write': {
            'code': 'navigation-hub',
            'reason': 'Advanced index control performs navigation only.',
        },
    },
    'model-capacity': {
        'read': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Model capacity controls are backed by modelCapacity.read and host state.',
        },
        'write': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Model capacity limits are updated via modelCapacity.set.',
        },
    },
    'model-capacity.maximum-waiting-model-calls': {
        'read': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Maximum waiting model calls is exposed via modelCapacity.read.',
        },
        'write': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Maximum waiting model calls is updated via modelCapacity.set.',
        },
    },
    'model-capacity.maximum-wait-in-seconds': {
        'read': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Maximum wait duration is exposed via modelCapacity.read.',
        },
        'write': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Maximum wait duration is updated via modelCapacity.set.',
        },
    },
    'model-capacity.use-unlimited-waiting': {
        'read': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Unlimited waiting toggle is exposed via modelCapacity.read.',
        },
        'write': {
            'code': 'state-backed-capacity-controls',
            'reason': 'Unlimited waiting toggle is updated via modelCapacity.set.',
        },
    },
    'tool-connections': {
        'read': {
            'code': 'shared-smart-tools-catalog',
            'reason': 'Tool connections are read through smartTools.catalog.',
        },
    },
    'tool-connections.mcp-connections': {
        'read': {
            'code': 'shared-smart-tools-catalog',
            'reason': 'MCP connections are read through smartTools.catalog.',
        },
    },
    'ready-conversations': {
        'read': {
            'code': 'state-snapshot-read',
            'reason': 'Ready conversation retention settings are exposed in host state without a separate read action.',
        },
    },
    'ready-conversations.ready-conversations': {
        'read': {
            'code': 'state-snapshot-read',
            'reason': 'Ready conversation retention settings are exposed in host state without a separate read action.',
        },
    },
    'linked-instances': {
        'read': {
            'code': 'privileged-http-management',
            'reason': 'Linked Amplifier instance pairing uses dedicated authenticated host management routes rather than agent bridge actions.',
        },
        'write': {
            'code': 'privileged-http-management',
            'reason': 'Pairing or revoking linked Amplifier instances is user-gated on the authenticated management surface.',
        },
    },
    'linked-instances.connections-between-amplifiers': {
        'read': {
            'code': 'privileged-http-management',
            'reason': 'Linked Amplifier connections are inspected only through authenticated host management endpoints.',
        },
        'write': {
            'code': 'privileged-http-management',
            'reason': 'Linking or unlinking Amplifier instances requires direct user confirmation outside agent actions.',
        },
    },
    'remote-sign-in': {
        'read': {
            'code': 'credential-boundary',
            'reason': 'Remote sign-in password configuration is intentionally isolated behind private browser/host credential boundaries.',
        },
        'write': {
            'code': 'credential-boundary',
            'reason': 'Remote sign-in passwords must be entered privately by the user, never via agent actions.',
        },
    },
    'sign-in-password': {
        'read': {
            'code': 'credential-boundary',
            'reason': 'Sign-in password state is isolated behind private credential boundaries.',
        },
        'write': {
            'code': 'credential-boundary',
            'reason': 'Sign-in passwords must be entered privately by the user in Settings, never through agent actions.',
        },
    },
    'companion': {
        'read': {
            'code': 'desktop-companion-native-only',
            'reason': 'Desktop Companion preferences live in the native companion desktop app on this computer, not in host bridge state.',
        },
        'write': {
            'code': 'desktop-companion-native-only',
            'reason': 'Desktop Companion settings are written only through the native companion interface on this computer.',
        },
    },
    'repair': {
        'read': {
            'code': 'state-or-repair-info',
            'reason': 'Backup & repair diagnostics are surfaced via maintenance.repairInfo / host state.',
        },
    },
    'repair.create-full-backup': {
        'read': {
            'code': 'imperative-action-only',
            'reason': 'Creating a full backup is an imperative maintenance action with no separate configuration read.',
        },
    },
    'privacy': {
        'read': {
            'code': 'navigation-hub',
            'reason': 'Privacy & files groups access-approvals, file permissions, diagnostics, history, storage, and reset pages.',
        },
        'write': {
            'code': 'navigation-hub',
            'reason': 'Privacy & files delegates all mutations to its child settings pages.',
        },
    },
    'privacy.privacy-files': {
        'read': {
            'code': 'navigation-hub',
            'reason': 'Privacy & files summary links to child privacy pages.',
        },
        'write': {
            'code': 'navigation-hub',
            'reason': 'Privacy & files summary performs navigation only.',
        },
    },
    'diagnostics.diagnostic-capture': {
        'read': {
            'code': 'page-read-action',
            'reason': 'Diagnostic capture settings are read via diagnostics.records.',
        },
    },
    'history': {
        'read': {
            'code': 'history-query-family',
            'reason': 'Saved work is queried via history.list / history.shared.list in the history query family.',
        },
    },
    'history.import-a-conversation-file': {
        'read': {
            'code': 'imperative-action-only',
            'reason': 'Importing a conversation file is an imperative upload/import action with no persistent setting to read.',
        },
    },
    'storage.review-unused-copies': {
        'write': {
            'code': 'read-only-preview',
            'reason': 'Review unused copies is a read-only preview action (storage.cleanup.preview); deletion uses storage.cleanup.run.',
        },
    },
    'reset': {
        'read': {
            'code': 'destructive-imperative-only',
            'reason': 'Reset is a destructive user-confirmed maintenance workflow with no persistent setting to read.',
        },
    },
    'reset.reset': {
        'read': {
            'code': 'destructive-imperative-only',
            'reason': 'Reset is a destructive imperative workflow with no persistent configuration state to read.',
        },
    },
}

# Non-Settings navigation targets exposed alongside Settings so agents and UI
# never invent legacy Settings breadcrumbs for Chat options or Canvas Library.
NON_SETTINGS_NAVIGATION_TARGETS: tuple[dict, ...] = (
    {
        'id': 'memory',
        'label': 'Memory & past work',
        'surface': 'chat-options',
        'panel': 'chat-memory',
        'pageId': 'chat-memory',
        'breadcrumbs': ['Chat options', 'Advanced', 'Memory & past work'],
        'scope': 'workspace',
        'keywords': ['memory', 'recall', 'past work', 'remember'],
        'readActions': ['memory.status', 'memory.list'],
        'writeActions': ['memory.configure'],
    },
    {
        'id': 'chat-models',
        'label': 'Models & modules',
        'surface': 'chat-options',
        'panel': 'chat-models',
        'pageId': 'chat-models',
        'breadcrumbs': ['Chat options', 'Models & modules'],
        'scope': 'conversation',
        'keywords': ['loaded modules', 'share bundle', 'chat model', 'bundle'],
        'readActions': ['conversation.configuration'],
        'writeActions': ['conversation.configure'],
    },
    {
        'id': 'chat-advanced',
        'label': 'Advanced chat options',
        'surface': 'chat-options',
        'panel': 'chat-advanced',
        'pageId': 'chat-advanced',
        'breadcrumbs': ['Chat options', 'Advanced'],
        'scope': 'conversation',
        'keywords': ['runtime', 'chat runtime', 'advanced chat'],
        'readActions': ['conversation.configuration'],
        'writeActions': ['conversation.configure'],
    },
    {
        'id': 'session-details',
        'label': 'Conversation details',
        'surface': 'chat-options',
        'panel': 'session-details',
        'pageId': 'session-details',
        'breadcrumbs': ['Chat options', 'Conversation details'],
        'scope': 'conversation',
        'keywords': ['conversation', 'session info', 'chat details'],
        'readActions': ['session.inspect'],
        'writeActions': ['session.rename'],
    },
    {
        'id': 'canvas-outputs',
        'label': 'Outputs',
        'surface': 'canvas-library',
        'panel': 'canvas-library',
        'pageId': 'outputs',
        'breadcrumbs': ['Canvas', 'Library', 'Outputs'],
        'scope': 'workspace',
        'keywords': ['outputs', 'deliverables', 'canvas outputs'],
        'readActions': ['outputs.list'],
        'writeActions': [],
        'emptyActionJustifications': {
            'write': {
                'code': 'read-only-library-view',
                'reason': 'Canvas Library Outputs is a read/browse surface; outputs are produced by workspace work and actions.',
            },
        },
    },
    {
        'id': 'canvas-publishing',
        'label': 'Publishing',
        'surface': 'canvas-library',
        'panel': 'canvas-library',
        'pageId': 'publishing',
        'breadcrumbs': ['Canvas', 'Library', 'Publishing'],
        'scope': 'workspace',
        'keywords': ['publishing', 'publish', 'share output'],
        'readActions': ['publishing.list', 'publishing.status'],
        'writeActions': ['publishing.deploy'],
    },
)

# Source-only/older client builds have no generated catalog. Keep a small usable
# fallback, never an always-injected prompt. The shipped client owns its labels.
_FALLBACK_PAGES = {
    'ai-connections': ('AI connections', 'AI connections'),
    'chat-input': ('General', 'Chat & input'),
    'workspaces': ('General', 'Workspaces'),
    'smart-tools': ('Connected apps', 'Smart Tools'),
    'appearance': ('Appearance & notifications', 'Appearance'),
    'notifications': ('Appearance & notifications', 'Notifications'),
    'privacy': ('Privacy & data', 'Privacy & files'),
    'history': ('Privacy & data', 'Saved work'),
    'storage': ('Privacy & data', 'Storage'),
    'updates': ('Updates & repair', 'Updates'),
    'repair': ('Updates & repair', 'Backup & repair'),
    'computers': ('Computers & connections', 'Computers'),
    'remote-sign-in': ('Computers & connections', 'Sign-in from other devices'),
    'routing': ('Connected apps', 'Advanced', 'Model rules'),
    'providers': ('Connected apps', 'Advanced', 'Provider configuration'),
    'testing': ('Connected apps', 'Advanced', 'Environments'),
    'external-agents': ('Connected apps', 'Advanced', 'External agents'),
    'app-bundles': ('Connected apps', 'Advanced', 'Configured bundles'),
    'defaults': ('Connected apps', 'Advanced', 'Conversation defaults'),
    'diagnostics': ('Privacy & data', 'Privacy & files', 'App diagnostic capture'),
}

_FALLBACK_PAGE_ACTIONS = {
    'ai-connections': (['providers.list', 'routing.list'], ['providers.save']),
    'chat-input': (['providers.chatHelpers'], ['providers.configureChatHelpers']),
    'workspaces': (['locations.list'], ['settings.update', 'view.update']),
    'smart-tools': (['smartTools.catalog'], ['smartTools.configure']),
    'appearance': (['appearance.preferences.read'], ['appearance.preferences.update', 'appearance.preferences.select']),
    'notifications': (['notifications.get'], ['notifications.save']),
    'history': ([], ['history.importFile', 'history.cleanup']),
    'storage': (['storage.cleanup.read', 'storage.cleanup.preview'], ['storage.cleanup.save', 'storage.cleanup.run']),
    'updates': (['updates.check', 'updates.diagnostics'], ['updates.install']),
    'repair': ([], ['maintenance.backup']),
    'computers': (['computers.list'], ['computers.connect', 'computers.select']),
    'routing': (['routing.list'], ['routing.save']),
    'providers': (['providers.list', 'providers.models'], ['providers.save']),
    'testing': (['testing.capacity.read'], ['testing.capacity.save']),
    'external-agents': (['externalAgents.list'], ['externalAgents.save']),
    'app-bundles': (['bundles.list'], ['bundles.toggle']),
    'defaults': (['bundles.list'], ['bundle.default']),
    'diagnostics': (['diagnostics.records'], ['diagnostics.configure']),
}


def _justify_entry(entry: dict) -> dict:
    """Attach explicit structured justifications whenever readActions or writeActions is empty."""
    entry_id = entry.get('id')
    if not isinstance(entry_id, str) or not entry_id:
        return entry
    page_id = entry.get('pageId')
    reads = entry.get('readActions') or []
    writes = entry.get('writeActions') or []
    existing = dict(entry.get('emptyActionJustifications') or {})

    if not reads and 'read' not in existing:
        if entry_id in _EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS and 'read' in _EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS[entry_id]:
            existing['read'] = dict(_EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS[entry_id]['read'])
        elif page_id == 'companion' and entry.get('storage') in {'This computer', 'Preview only'}:
            existing['read'] = {
                'code': 'desktop-companion-native-only',
                'reason': f'Desktop Companion control "{entry["label"]}" ({entry["storage"]}) is owned by the native companion app, not host bridge state.',
            }

    if not writes and 'write' not in existing:
        if entry_id in _EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS and 'write' in _EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS[entry_id]:
            existing['write'] = dict(_EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS[entry_id]['write'])
        elif page_id == 'companion' and entry.get('storage') in {'This computer', 'Preview only'}:
            existing['write'] = {
                'code': 'desktop-companion-native-only',
                'reason': f'Desktop Companion control "{entry["label"]}" ({entry["storage"]}) is mutated only in the native companion UI.',
            }

    if existing:
        entry['emptyActionJustifications'] = existing
    return entry


def _fallback_entries():
    entries = []
    for page, labels in _FALLBACK_PAGES.items():
        reads, writes = _FALLBACK_PAGE_ACTIONS.get(page, ([], []))
        entries.append(_justify_entry({
            'id': page,
            'label': labels[-1],
            'breadcrumbs': ['Settings', *labels],
            'pageId': page,
            'scope': 'app',
            'readActions': list(reads),
            'writeActions': list(writes),
        }))
    for identity, label, page, scope, reads, writes, pref_keys in (
        ('appearance.chat-width', 'Chat width', 'appearance', 'This browser', ['client.preferences.read'], ['client.preferences.update'], ['chatWidth', 'chatWidthPercent']),
        ('chat-input.enter-return-key', 'Enter / Return key', 'chat-input', 'This browser', ['client.preferences.read'], ['client.preferences.update'], ['enterReturnKey']),
        ('chat-input.when-sending-a-message', 'When sending a message', 'chat-input', 'This browser', ['client.preferences.read'], ['client.preferences.update'], ['sendScrollBehavior']),
        ('plan-location', 'Plan location', 'appearance', 'device', ['appearance.preferences.read'], ['appearance.preferences.update'], None),
        ('reasoning-effort', 'Reasoning effort', 'ai-connections', 'app', ['providers.list'], ['providers.save'], None),
        ('automatic-cleanup', 'Automatic cleanup', 'storage', 'app', ['storage.cleanup.read'], ['storage.cleanup.save'], None),
        ('phone-notifications', 'Phone notifications', 'notifications', 'app', ['notifications.get'], ['notifications.save'], None),
        ('pinned-workspaces', 'Pinned workspaces', 'workspaces', 'device', ['locations.list'], ['view.update'], None),
        ('sign-in-password', 'Set or change the password', 'remote-sign-in', 'app', [], [], None),
    ):
        entries.append(_justify_entry({
            'id': identity,
            'label': label,
            'breadcrumbs': ['Settings', *_FALLBACK_PAGES[page], label],
            'pageId': page,
            'scope': scope,
            **({'storage': 'This browser'} if scope == 'This browser' else {}),
            **({'preferenceKeys': pref_keys} if pref_keys else {}),
            'readActions': list(reads),
            'writeActions': list(writes),
        }))
    for target in NON_SETTINGS_NAVIGATION_TARGETS:
        entries.append(_justify_entry(copy.deepcopy(target)))
    return entries


def _fallback_hierarchy():
    groups: dict[str, list[dict]] = {}
    for page_id, labels in _FALLBACK_PAGES.items():
        cat_title = labels[0]
        groups.setdefault(cat_title, []).append({
            'id': page_id,
            'title': labels[-1],
            'parent': 'advanced' if len(labels) > 2 and labels[1] == 'Advanced' else ('privacy' if len(labels) > 2 and labels[1] == 'Privacy & files' else None),
            'breadcrumbs': ['Settings', *labels],
        })
    return [
        {'id': _slug(title), 'title': title, 'pages': pages}
        for title, pages in groups.items()
    ]


def _slug(value):
    text = ''.join(ch.lower() if ch.isalnum() else '-' for ch in str(value or ''))
    return '-'.join(part for part in text.split('-') if part) or 'item'


def _read_build_metadata():
    try:
        raw = json.loads(BUILD_PATH.read_text(encoding='utf-8'))
        if isinstance(raw, dict):
            return {
                'version': raw.get('version') if isinstance(raw.get('version'), str) else None,
                'id': raw.get('id') if isinstance(raw.get('id'), str) else None,
            }
    except (OSError, ValueError, TypeError):
        pass
    return {'version': None, 'id': None}


def _entries_from_categories(value):
    categories = value.get('categories')
    if not isinstance(categories, list) or not categories:
        raise ValueError('Invalid settings catalog categories')
    entries = []
    seen = set()
    page_meta = {}
    for category in categories:
        if not isinstance(category, dict):
            raise ValueError('Invalid settings catalog category')
        cat_title = category.get('title')
        pages = category.get('pages')
        if not isinstance(cat_title, str) or not cat_title or not isinstance(pages, list):
            raise ValueError('Invalid settings catalog category')
        for page in pages:
            if isinstance(page, dict) and isinstance(page.get('id'), str) and isinstance(page.get('title'), str):
                page_meta[page['id']] = (
                    cat_title,
                    page['title'],
                    page.get('parent') if isinstance(page.get('parent'), str) else None,
                )

    def _page_breadcrumbs(cat_title, page):
        ancestors = []
        top_cat = cat_title
        cursor = page.get('parent') if isinstance(page.get('parent'), str) else None
        visited = {page.get('id')}
        while cursor and cursor not in visited and cursor in page_meta:
            visited.add(cursor)
            parent_cat, title, next_parent = page_meta[cursor]
            top_cat = parent_cat
            if title:
                ancestors.append(title)
            cursor = next_parent
        ancestors.reverse()
        crumbs = ['Settings', top_cat, *ancestors, page['title']]
        if isinstance(page.get('tab'), str) and page['tab']:
            crumbs.append(page['tab'])
        return crumbs

    grouped_categories = []
    for category in categories:
        if not isinstance(category, dict):
            raise ValueError('Invalid settings catalog category')
        cat_id = category.get('id') if isinstance(category.get('id'), str) and category.get('id') else _slug(category.get('title'))
        cat_title = category.get('title')
        pages = category.get('pages')
        if not isinstance(cat_title, str) or not cat_title or not isinstance(pages, list):
            raise ValueError('Invalid settings catalog category')
        cat_pages = []
        for page in pages:
            if not isinstance(page, dict):
                raise ValueError('Invalid settings catalog page')
            page_id = page.get('id')
            page_title = page.get('title')
            if not isinstance(page_id, str) or not page_id or not isinstance(page_title, str) or not page_title:
                raise ValueError('Invalid settings catalog page')
            page_crumbs = _page_breadcrumbs(cat_title, page)
            page_parent = page.get('parent') if isinstance(page.get('parent'), str) and page.get('parent') else None
            page_tab = page.get('tab') if isinstance(page.get('tab'), str) and page.get('tab') else None
            cat_pages.append({
                'id': page_id,
                'title': page_title,
                'parent': page_parent,
                **({'tab': page_tab} if page_tab else {}),
                'breadcrumbs': list(page_crumbs),
                'scope': page.get('scope') if isinstance(page.get('scope'), str) and page.get('scope') else 'app',
            })
            if page_id not in seen:
                seen.add(page_id)
                entries.append(_justify_entry({
                    'id': page_id,
                    'label': page_title,
                    'breadcrumbs': list(page_crumbs),
                    'pageId': page_id,
                    'categoryId': cat_id,
                    'categoryTitle': cat_title,
                    'parent': page_parent,
                    **({'tab': page_tab} if page_tab else {}),
                    'scope': page.get('scope') if isinstance(page.get('scope'), str) and page.get('scope') else 'app',
                    'keywords': list(page.get('keywords') or []),
                    'readActions': list(page.get('readActions') or []),
                    'writeActions': list(page.get('writeActions') or []),
                }))
            for section in page.get('sections') or []:
                if not isinstance(section, dict):
                    continue
                sec_title = section.get('title') if isinstance(section.get('title'), str) and section.get('title') else None
                for control in section.get('controls') or []:
                    if not isinstance(control, dict):
                        continue
                    label = control.get('label')
                    if not isinstance(label, str) or not label:
                        continue
                    base_id = control.get('id') if isinstance(control.get('id'), str) and control.get('id') else f'{page_id}.{_slug(label)}'
                    cid = base_id
                    n = 2
                    while cid in seen:
                        cid = f'{base_id}-{n}'
                        n += 1
                    seen.add(cid)
                    crumbs = list(page_crumbs)
                    if sec_title and sec_title != page_title:
                        crumbs.append(sec_title)
                    crumbs.append(label)
                    scope = (
                        control.get('scope') if isinstance(control.get('scope'), str) and control.get('scope') else (
                            control.get('storage') if isinstance(control.get('storage'), str) and control.get('storage') else (
                                page.get('scope') if isinstance(page.get('scope'), str) and page.get('scope') else 'app')))
                    read_actions = control.get('readActions')
                    write_actions = control.get('writeActions')
                    override = _HOST_CONTROL_ACTION_OVERRIDES.get(cid)
                    entry = {
                        'id': cid,
                        'label': label,
                        'breadcrumbs': crumbs,
                        'pageId': page_id,
                        'categoryId': cat_id,
                        'categoryTitle': cat_title,
                        'parent': page_parent,
                        **({'tab': page_tab} if page_tab else {}),
                        'scope': override['scope'] if override else scope,
                        **({'storage': override['storage']} if override else (
                            {'storage': control['storage']} if isinstance(control.get('storage'), str) and control.get('storage') else {})),
                        **({'preferenceKeys': list(override['preferenceKeys'])} if override else {}),
                        'keywords': list(control.get('keywords') or []),
                        'readActions': (
                            list(override['readActions']) if override else (
                                list(read_actions) if isinstance(read_actions, list) else list(page.get('readActions') or []))),
                        'writeActions': (
                            list(override['writeActions']) if override else (
                                list(write_actions) if isinstance(write_actions, list) else list(page.get('writeActions') or []))),
                    }
                    entries.append(_justify_entry(entry))
        grouped_categories.append({'id': cat_id, 'title': cat_title, 'pages': cat_pages})

    # Preserve semantic host breadcrumb targets if the client catalog didn't emit them under exact IDs.
    if 'sign-in-password' not in seen:
        desktop = next((row for pid in ('remote-sign-in', 'desktop', 'computers', 'install-app')
                        for row in entries if row['id'] == pid), None)
        base_crumbs = list(desktop['breadcrumbs']) if desktop else ['Settings', 'Computers & connections', 'Sign-in from other devices']
        seen.add('sign-in-password')
        entries.append(_justify_entry({
            'id': 'sign-in-password',
            'label': 'Set a password',
            'breadcrumbs': [*base_crumbs, 'Set a password'],
            'pageId': desktop['pageId'] if desktop else 'remote-sign-in',
            'scope': 'app',
            'keywords': ['password', 'sign in', 'remote'],
            'readActions': [],
            'writeActions': [],
        }))

    for target in NON_SETTINGS_NAVIGATION_TARGETS:
        if target['id'] not in seen:
            seen.add(target['id'])
            entries.append(_justify_entry(copy.deepcopy(target)))

    advanced_groups = []
    for group in value.get('advancedGroups') or []:
        if isinstance(group, dict) and isinstance(group.get('title'), str) and isinstance(group.get('pages'), list):
            advanced_groups.append({
                'title': group['title'],
                **({'description': group['description']} if isinstance(group.get('description'), str) else {}),
                'pages': [pid for pid in group['pages'] if isinstance(pid, str)],
            })

    return entries, grouped_categories, advanced_groups


def _reconciliation_metadata(source, catalog_version, entries, categories, build_meta, fallback_reason=None):
    catalog_page_ids = {
        page['id']
        for category in categories
        for page in category.get('pages', [])
        if isinstance(page, dict) and isinstance(page.get('id'), str)
    }
    if not catalog_page_ids:
        catalog_page_ids = {
            row['pageId']
            for row in entries
            if row.get('id') == row.get('pageId') and row.get('breadcrumbs', [None])[0] == 'Settings'
        }
    global_set = set(GLOBAL_PAGES)
    missing_from_global = sorted(catalog_page_ids - global_set)
    extra_in_global = sorted(global_set - catalog_page_ids) if source == 'client' and catalog_page_ids else []
    stale = source != 'client' or bool(missing_from_global) or bool(extra_in_global)
    status = 'synchronized' if not stale else ('fallback' if source != 'client' else 'drifted')
    return {
        'status': status,
        'stale': stale,
        'source': source,
        'catalogVersion': catalog_version,
        'clientBuildVersion': build_meta.get('version'),
        'clientBuildId': build_meta.get('id'),
        'missingFromGlobalPages': missing_from_global,
        'extraInGlobalPages': extra_in_global,
        **({'fallbackReason': fallback_reason} if fallback_reason else {}),
    }


@lru_cache(maxsize=2)
def _load_catalog(path, stamp, build_stamp):
    source = 'client'
    catalog_version = None
    grouped_categories = []
    advanced_groups = []
    fallback_reason = None
    build_meta = _read_build_metadata()
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8')) if stamp else None
        if isinstance(value, dict) and isinstance(value.get('version'), (int, str)):
            catalog_version = value['version']
        if isinstance(value, dict) and isinstance(value.get('categories'), list):
            entries, grouped_categories, advanced_groups = _entries_from_categories(value)
        else:
            raw_entries = value.get('entries') if isinstance(value, dict) else value
            entries = [_justify_entry(dict(row)) if isinstance(row, dict) else row for row in raw_entries] if isinstance(raw_entries, list) else raw_entries
        if not isinstance(entries, list) or not entries:
            raise ValueError('No settings catalog')
        if any(not isinstance(row, dict) or not all(isinstance(row.get(key), str) and row[key]
                   for key in ('id', 'label', 'pageId'))
               or not isinstance(row.get('breadcrumbs'), list)
               or not row['breadcrumbs']
               or not all(isinstance(part, str) and part for part in row['breadcrumbs']) for row in entries):
            raise ValueError('Invalid settings catalog')
        if len({row['id'] for row in entries}) != len(entries):
            raise ValueError('Duplicate settings catalog IDs')
    except (OSError, ValueError, TypeError) as exc:
        entries = _fallback_entries()
        grouped_categories = _fallback_hierarchy()
        advanced_groups = []
        source = 'fallback'
        catalog_version = None
        fallback_reason = str(exc) or 'Catalog file unavailable'
    reconciliation = _reconciliation_metadata(
        source, catalog_version, entries, grouped_categories, build_meta, fallback_reason=fallback_reason,
    )
    revision = hashlib.sha256(json.dumps({
        'entries': entries,
        'categories': grouped_categories,
        'advancedGroups': advanced_groups,
        'catalogVersion': catalog_version,
        'clientBuildId': build_meta.get('id'),
    }, sort_keys=True).encode()).hexdigest()
    return revision, entries, source, catalog_version, grouped_categories, advanced_groups, reconciliation


def _current_catalog_bundle():
    try:
        info = CATALOG_PATH.stat()
        stamp = info.st_mtime_ns, info.st_size
    except OSError:
        stamp = None
    try:
        binfo = BUILD_PATH.stat()
        build_stamp = binfo.st_mtime_ns, binfo.st_size
    except OSError:
        build_stamp = None
    return _load_catalog(str(CATALOG_PATH), stamp, build_stamp)


def settings_catalog(query=None):
    """Fast local discovery; no provider call, runtime hydration or credentials."""
    if query is not None and (not isinstance(query, str) or len(query) > 500):
        raise ValueError('Settings query must be text of up to 500 characters.')
    revision, entries, source, catalog_version, categories, advanced_groups, reconciliation = _current_catalog_bundle()
    terms = (query or '').casefold().split()
    matches = [row for row in entries if all(term in json.dumps(row, ensure_ascii=False).casefold()
                                             for term in terms)]
    return {
        'revision': revision,
        'source': source,
        'catalogVersion': catalog_version,
        'categories': copy.deepcopy(categories),
        'advancedGroups': copy.deepcopy(advanced_groups),
        'navigationTargets': copy.deepcopy(list(NON_SETTINGS_NAVIGATION_TARGETS)),
        'browserPreferences': preference_catalog_metadata(),
        'reconciliation': copy.deepcopy(reconciliation),
        'entries': copy.deepcopy(matches),
        'total': len(matches),
    }


def catalog_entries(query=None):
    return settings_catalog(query)['entries']


def resolve_breadcrumb(target_id):
    row = next((entry for entry in catalog_entries() if entry['id'] == target_id), None)
    return ' → '.join(row['breadcrumbs']) if row else 'Settings'


CHAT_PAGES = {'conversation': 'session-details', 'runtime': 'chat-advanced',
              'loaded-modules': 'chat-models', 'share-bundle': 'chat-models', 'recall': 'chat-memory'}

# Legacy Settings deep-link page IDs kept for backwards-compatible deep linking
# via route_legacy / settings.open (remapped to their live Settings page).
LEGACY_PAGE_REDIRECTS = {
    'desktop': 'computers',
    'custom-appearance': 'appearance',
}


def route_legacy(state, patch):
    if patch.get('panel', state.get('view', {}).get('panel')) not in {'settings', 'appearance'}:
        return patch
    if 'image-generation' in patch.get('settingsExpanded', []):
        patch = {**patch, 'settingsExpanded': ['ai-connections']}
    expanded = patch.get('settingsExpanded', [])
    if expanded and any(p in LEGACY_PAGE_REDIRECTS for p in expanded):
        patch = {**patch, 'settingsExpanded': [LEGACY_PAGE_REDIRECTS.get(p, p) for p in expanded]}
    page = next((p for p in patch.get('settingsExpanded', []) if p in CHAT_PAGES or p in {'outputs', 'publishing'}), None)
    if page in CHAT_PAGES:
        return {**patch, 'panel': CHAT_PAGES[page], 'settingsExpanded': [], 'settingsCanvas': False}
    if page in {'outputs', 'publishing'}:
        return {**patch, 'panel': None, 'settingsExpanded': [], 'settingsCanvas': False,
                'canvasDraft': {**state.get('view', {}).get('canvasDraft', {}), 'library': True, 'delivery': page}}
    return patch


# Supported deep-link IDs are synchronized 1:1 with the shipped client
# settings-catalog.json pages. Automated drift tests enforce exact parity.
GLOBAL_PAGES = (
    'ai-connections', 'overview',
    'chat-input', 'workspaces', 'workspace-starters', 'instance-branding',
    'voice', 'automation', 'install-app',
    'smart-tools', 'testing', 'external-agents', 'advanced', 'model-capacity',
    'providers', 'routing', 'app-bundles', 'add-bundles', 'defaults',
    'registries', 'tool-connections', 'ready-conversations',
    'computers', 'linked-instances', 'remote-sign-in',
    'appearance', 'notifications', 'companion',
    'updates', 'repair',
    'privacy', 'access-approvals', 'permissions', 'diagnostics', 'history',
    'storage', 'reset',
)


def settings_state(state):
    view = state.get('view', {})
    revision, entries, source, catalog_version, categories, advanced_groups, reconciliation = _current_catalog_bundle()
    pages = {}
    page_hierarchy = {}
    for entry in entries:
        if entry['pageId'] in GLOBAL_PAGES and entry['id'] == entry['pageId']:
            pages[entry['pageId']] = entry['label']
            page_hierarchy[entry['pageId']] = {
                'id': entry['pageId'],
                'title': entry['label'],
                'breadcrumbs': list(entry['breadcrumbs']),
                'parent': entry.get('parent'),
                **({'tab': entry['tab']} if 'tab' in entry else {}),
                **({'categoryId': entry['categoryId'], 'categoryTitle': entry['categoryTitle']}
                   if 'categoryId' in entry else {}),
            }
    raw_page = next((p for p in view.get('settingsExpanded', []) if p in GLOBAL_PAGES or p in LEGACY_PAGE_REDIRECTS), 'ai-connections')
    active_page = LEGACY_PAGE_REDIRECTS.get(raw_page, raw_page)
    active_info = page_hierarchy.get(active_page)
    return {
        'surface': 'canvas' if state.get('canvas', {}).get('kind') == 'settings' and state.get('canvas', {}).get('open') and not view.get('canvasDraft', {}).get('library') and view.get('panel') not in {'settings', 'appearance'} else 'dialog' if view.get('panel') in {'settings', 'appearance'} else 'closed',
        'page': active_page,
        'breadcrumbs': list(active_info['breadcrumbs']) if active_info else ['Settings'],
        'pages': [{'id': key, 'title': value} for key, value in pages.items()],
        'pageDetails': [copy.deepcopy(info) for info in page_hierarchy.values()],
        'categories': copy.deepcopy(categories),
        'advancedGroups': copy.deepcopy(advanced_groups),
        'chatPages': CHAT_PAGES,
        'navigationTargets': copy.deepcopy(list(NON_SETTINGS_NAVIGATION_TARGETS)),
        'catalogRevision': revision,
        'catalogSource': source,
        'catalogVersion': catalog_version,
        'reconciliation': copy.deepcopy(reconciliation),
        'setupStep': view.get('setupJourney'),
        **({'setupGuide': 'Ask what the user wants to work on. Offer to finish settings, then an optional tour: file attachments, Canvas outputs, workspaces and pins, plans and Chat overview, dictation or voice, and images. Demonstrate only chosen features. Explain changes and any paid or external action first. Offer to skip to a new chat. Credentials must be entered privately in Settings.'} if view.get('setupJourney') == 'assisted' else {}),
    }


def open_canvas(state, db, *, kind='settings'):
    """Reopen a chat-owned native live view without snapshotting its private data."""
    from .canvas_library import remember, load, scope
    from .workspace_canvas import canvas_command
    remember(state, db)
    row = next((row for row in state.get('canvasArtifacts', [])
                if row.get('kind') == kind and scope(state, row)), None)
    if row:
        load(state, db, row['id'])
    else:
        canvas_command(state, 'canvas.show', {'kind': kind}, 'app')
        remember(state, db)
