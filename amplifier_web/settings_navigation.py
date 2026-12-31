"""Discover client-owned Settings labels, live grouped hierarchy, and supported deep links."""
import copy
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re

from .client_preferences import CATALOG_CONTROL_KEYS as CLIENT_PREFERENCE_CONTROLS
from .client_preferences import PREFERENCE_SPECS, preference_catalog_metadata

CATALOG_PATH = Path(__file__).parent / 'static' / 'settings-catalog.json'
BUILD_PATH = Path(__file__).parent / 'static' / 'build.json'

# Browser-local controls are operated through the client.preferences.* bridge.
_BRIDGE_ACTIONS = {
    'readActions': ('client.preferences.read',),
    'writeActions': ('client.preferences.update',),
}

_CAPACITY = (('modelCapacity.read',), ('modelCapacity.set',))
_SMART_TOOLS_READ = (('smartTools.catalog',), ())
_TERMINAL = (('terminal.devices',), ('terminal.prepare', 'terminal.revoke'))
_SCHEDULE = (('schedule.list', 'schedule.overview'),
             ('schedule.create', 'schedule.update', 'schedule.pause', 'schedule.resume', 'schedule.cancel'))

# Registered host actions for entries where the client catalog declares none,
# as (readActions, writeActions). They fill empty sides only; anything the
# client catalog declares itself is kept.
_HOST_ACTIONS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    'overview': (('providers.list', 'routing.list'), ()),
    'automation': (_TERMINAL[0] + _SCHEDULE[0], _TERMINAL[1] + _SCHEDULE[1]),
    'automation.terminal-commands': _TERMINAL,
    'automation.scheduled-automations': _SCHEDULE,
    'smart-tools.installed-smart-tools': _SMART_TOOLS_READ,
    'smart-tools.mcp-connections': _SMART_TOOLS_READ,
    'tool-connections': _SMART_TOOLS_READ,
    'tool-connections.mcp-connections': _SMART_TOOLS_READ,
    'model-capacity': _CAPACITY,
    'model-capacity.maximum-waiting-model-calls': _CAPACITY,
    'model-capacity.maximum-wait-in-seconds': _CAPACITY,
    'model-capacity.use-unlimited-waiting': _CAPACITY,
    'repair': (('maintenance.repairInfo',), ()),
    'diagnostics.diagnostic-capture': (('diagnostics.records',), ()),
    'history': (('history.list', 'history.shared.list'), ()),
}

# Explicit, structured justifications keyed by entry ID for entries where
# readActions and/or writeActions remain intentionally empty.
_EXPLICIT_EMPTY_ACTION_JUSTIFICATIONS: dict[str, dict[str, dict[str, str]]] = {
    'overview': {
        'write': {
            'code': 'navigation-landing-page',
            'reason': 'Settings overview performs no direct changes; manage connections on the AI connections page.',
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
    'notifications.topic-name': {
        'write': {
            'code': 'credential-boundary',
            'reason': 'The ntfy topic name is a write-only credential stored in private keys.env via browser POST /api/notifications/credentials, never through agent actions.',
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
    'history.import-a-conversation-file': {
        'read': {
            'code': 'imperative-action-only',
            'reason': 'Importing a conversation file is an imperative upload/import action with no persistent setting to read.',
        },
    },
    'storage.review-unused-copies': {
        'write': {
            'code': 'read-only-preview',
            'reason': 'Review unused copies is a preview that changes nothing; deletion is the separate Clean up now control.',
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
# never invent legacy Settings breadcrumbs. Labels and breadcrumbs are the
# shipped client's own titles: the chat header menu is "Chat", and Canvas
# delivery sections live in its "Chat overview".
NON_SETTINGS_NAVIGATION_TARGETS: tuple[dict, ...] = (
    {
        'id': 'memory',
        'label': 'Memory & past work',
        'surface': 'chat',
        'panel': 'chat-memory',
        'pageId': 'chat-memory',
        'breadcrumbs': ['Chat', 'Advanced', 'Memory & past work'],
        'scope': 'workspace',
        'keywords': ['memory', 'recall', 'past work', 'remember'],
        'readActions': ['memory.status', 'memory.list'],
        'writeActions': ['memory.configure'],
    },
    {
        'id': 'chat-models',
        'label': 'Model & tools',
        'surface': 'chat',
        'panel': 'chat-models',
        'pageId': 'chat-models',
        'breadcrumbs': ['Chat', 'Advanced', 'Model & tools'],
        'scope': 'conversation',
        'keywords': ['loaded modules', 'share bundle', 'chat model', 'bundle', 'models'],
        'readActions': ['conversation.configuration'],
        'writeActions': ['conversation.configure'],
    },
    {
        'id': 'chat-advanced',
        'label': 'Advanced',
        'surface': 'chat',
        'panel': 'chat-advanced',
        'pageId': 'chat-advanced',
        'breadcrumbs': ['Chat', 'Advanced'],
        'scope': 'conversation',
        'keywords': ['runtime', 'chat runtime', 'advanced chat'],
        'readActions': ['conversation.configuration'],
        'writeActions': ['conversation.configure'],
    },
    {
        'id': 'session-details',
        'label': 'Chat info',
        'surface': 'chat',
        'panel': 'session-details',
        'pageId': 'session-details',
        'breadcrumbs': ['Chat', 'Chat info'],
        'scope': 'conversation',
        'keywords': ['conversation', 'session info', 'chat details'],
        'readActions': ['session.inspect'],
        'writeActions': ['session.rename'],
    },
    {
        'id': 'canvas-outputs',
        'label': 'Outputs & review',
        'surface': 'canvas',
        'canvasDelivery': 'outputs',
        'pageId': 'outputs',
        'breadcrumbs': ['Canvas', 'Chat overview', 'Outputs & review'],
        'scope': 'conversation',
        'keywords': ['outputs', 'deliverables', 'canvas outputs', 'review'],
        'readActions': ['outputs.list', 'outputs.read'],
        'writeActions': ['outputs.write', 'outputs.review', 'outputs.comment',
                         'outputs.attach', 'outputs.unlink', 'outputs.relink'],
    },
    {
        'id': 'canvas-publishing',
        'label': 'Publishing',
        'surface': 'canvas',
        'canvasDelivery': 'publishing',
        'pageId': 'publishing',
        'breadcrumbs': ['Canvas', 'Chat overview', 'Publishing'],
        'scope': 'conversation',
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
    'voice': ('General', 'Voice'),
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
    'voice': (['voice.configuration'], ['voice.configure']),
    'appearance': (['appearance.preferences.read'], ['appearance.preferences.update', 'appearance.preferences.select']),
    'notifications': (
        ['notifications.get', 'notifications.status'],
        [
            'notifications.save',
            'notifications.configure',
            'notifications.test',
            'notifications.telegram.pairStart',
            'notifications.telegram.pairPoll',
            'notifications.telegram.pairCancel',
            'notifications.telegram.approvePairing',
        ],
    ),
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


def _complete_actions(entry: dict) -> dict:
    """Fill known host actions, then justify whichever side is still empty."""
    entry_id = entry.get('id')
    if not isinstance(entry_id, str) or not entry_id:
        return entry
    for field, actions in zip(('readActions', 'writeActions'), _HOST_ACTIONS.get(entry_id, ((), ()))):
        if actions and not entry.get(field):
            entry[field] = list(actions)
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


def _bash_command_safety_entry(registries=None):
    base_crumbs = (
        list(registries['breadcrumbs'])
        if isinstance(registries, dict) and registries.get('breadcrumbs')
        else ['Settings', 'Connected apps', 'Advanced', 'Module & source registries']
    )
    entry = {
        'id': 'registries.bash-command-safety',
        'label': 'Bash command safety (tool-bash)',
        'breadcrumbs': [*base_crumbs, 'Bash command safety (tool-bash)'],
        'pageId': registries['pageId'] if isinstance(registries, dict) and registries.get('pageId') else 'registries',
        'scope': 'Global, project, or workspace-local settings (new sessions)',
        'keywords': [
            'bash',
            'tool-bash',
            'sudo',
            'safety',
            'safety_profile',
            'safety_overrides',
            'denied_commands',
            'allowed_commands',
            'command',
            'command safety',
            'privilege',
            'privilege escalation',
            'rm -rf',
            'strict',
            'standard',
            'permissive',
            'unrestricted',
            'full access',
        ],
        'readActions': ['modules.list'],
        'writeActions': ['modules.save', 'modules.remove'],
        'moduleConfig': {
            'section': 'tools',
            'module': 'tool-bash',
            'scopes': ['global', 'project', 'local'],
            'takesEffect': 'new_sessions',
            'keys': {
                'safety_profile': "One of 'strict' (default), 'standard', 'permissive', or 'unrestricted'.",
                'allowed_commands': (
                    "Exact or narrow prefix command patterns allowed when safety_profile is 'standard' or "
                    "'permissive' (for example ['sudo apt-get update']). Matches the entire command string before block rules."
                ),
                'denied_commands': "Additional custom command patterns to block (for example ['rm -rf *', 'curl * | bash']).",
                'safety_overrides': (
                    "Object with 'allow' (narrow exact/prefix patterns checked against the entire command string before block rules "
                    "under 'standard' or 'permissive') and 'block' (additional blocked patterns)."
                ),
            },
            'guidance': (
                "Full access controls approval prompts and file boundaries, while tool-bash module configuration "
                "independently controls blocked and allowed shell commands such as sudo and rm -rf. "
                "The default safety_profile is 'strict', which enforces all built-in blocks and ignores allowlist overrides. "
                "The 'permissive' profile retains core catastrophic blocks (rm -rf /, rm -fr /, fork bombs) while relaxing "
                "sudo, su, rm -rf ~, dd, mkfs, device writes, passwd, chmod 777 /, and chown -R /; custom denied_commands "
                "or safety_overrides.block can still be added. "
                "The 'standard' profile enforces the same built-in blocks as 'strict' but honors allowed_commands and "
                "safety_overrides.allow. Because allowlist patterns match the entire command string before block rules, "
                "a broad wildcard such as 'sudo *' also exempts chained commands like 'sudo true; rm -rf /'; prefer narrow "
                "exact or command-prefix patterns (for example ['sudo apt-get update']). "
                "Save section='tools', module='tool-bash' via modules.save in global, project, or local scope "
                "(authorized in Full access or with a 'modules' capability grant; takes effect in new sessions)."
            ),
        },
    }
    if isinstance(registries, dict):
        for field in ('categoryId', 'categoryTitle', 'parent'):
            if registries.get(field):
                entry[field] = registries[field]
    return _complete_actions(entry)


def _notification_delivery_entry(notifications=None):
    """Agent-facing guidance for notification delivery, Telegram, quiet hours, redaction, and two-way controls."""
    base_crumbs = (
        list(notifications['breadcrumbs'])
        if notifications
        else ['Settings', *_FALLBACK_PAGES['notifications']]
    )
    label = 'Telegram, quiet hours, redaction and delivery test'
    entry = {
        'id': 'notifications.delivery-actions',
        'label': label,
        'breadcrumbs': [*base_crumbs, label],
        'pageId': 'notifications',
        'scope': 'app',
        'keywords': [
            'telegram', 'bot token', 'chat id', 'quiet hours', 'do not disturb',
            'redaction', 'preview', 'test notification', 'two-way', 'pairing',
        ],
        'readActions': ['notifications.get', 'notifications.status'],
        'writeActions': ['notifications.save', 'notifications.configure', 'notifications.test'],
        'guidance': (
            'Telegram, quiet hours, message detail/redaction, Send test, and opt-in two-way reply controls '
            'are available in Settings -> Appearance & notifications -> Notifications. '
            'Use notifications.status/notifications.get to inspect and notifications.configure/notifications.save '
            'for non-secret preferences (triggers, quietHours, previewMode, channel switches). '
            'notifications.test sends a test message even during quiet hours. '
            'Credentials (botToken, token, topic) are write-only in private keys.env via browser POST /api/notifications/credentials '
            'and chatId is write-only and never read back; '
            'routing targets, Telegram owner pairing, and opt-in two-way reply approval require a human UI session.'
        ),
    }
    if notifications:
        for field in ('categoryId', 'categoryTitle', 'parent'):
            if notifications.get(field):
                entry[field] = notifications[field]
    return _complete_actions(entry)


def _fallback_entries():
    entries = []
    for page, labels in _FALLBACK_PAGES.items():
        reads, writes = _FALLBACK_PAGE_ACTIONS.get(page, ([], []))
        entries.append(_complete_actions({
            'id': page,
            'label': labels[-1],
            'breadcrumbs': ['Settings', *labels],
            'pageId': page,
            'scope': 'app',
            'readActions': list(reads),
            'writeActions': list(writes),
        }))
    for control_id, keys in CLIENT_PREFERENCE_CONTROLS.items():
        spec = PREFERENCE_SPECS[keys[0]]
        page, label = spec['pageId'], spec['controls'][control_id]
        entries.append(_complete_actions({
            'id': control_id,
            'label': label,
            'breadcrumbs': ['Settings', *_FALLBACK_PAGES[page], label],
            'pageId': page,
            'scope': 'This browser',
            'storage': 'This browser',
            'preferenceKeys': list(keys),
            **{field: list(actions) for field, actions in _BRIDGE_ACTIONS.items()},
        }))
    for identity, label, page, scope, reads, writes in (
        ('plan-location', 'Plan location', 'appearance', 'device', ['appearance.preferences.read'], ['appearance.preferences.update']),
        ('reasoning-effort', 'Reasoning effort', 'ai-connections', 'app', ['providers.list'], ['providers.save']),
        ('automatic-cleanup', 'Automatic cleanup', 'storage', 'app', ['storage.cleanup.read'], ['storage.cleanup.save']),
        (
            'phone-notifications',
            'Phone notifications',
            'notifications',
            'app',
            ['notifications.get', 'notifications.status'],
            [
                'notifications.save',
                'notifications.configure',
                'notifications.test',
                'notifications.telegram.pairStart',
                'notifications.telegram.pairPoll',
                'notifications.telegram.pairCancel',
                'notifications.telegram.approvePairing',
            ],
        ),
        ('pinned-workspaces', 'Pinned workspaces', 'workspaces', 'device', ['locations.list'], ['view.update']),
        ('sign-in-password', 'Set or change the password', 'remote-sign-in', 'app', [], []),
    ):
        entries.append(_complete_actions({
            'id': identity,
            'label': label,
            'breadcrumbs': ['Settings', *_FALLBACK_PAGES[page], label],
            'pageId': page,
            'scope': scope,
            'readActions': list(reads),
            'writeActions': list(writes),
        }))
    entries.append(_bash_command_safety_entry())
    entries.append(_notification_delivery_entry())
    for target in NON_SETTINGS_NAVIGATION_TARGETS:
        entries.append(_complete_actions(copy.deepcopy(target)))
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
                entries.append(_complete_actions({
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
                    storage = control.get('storage') if isinstance(control.get('storage'), str) and control.get('storage') else None
                    preference_keys = CLIENT_PREFERENCE_CONTROLS.get(cid)
                    actions, bridged = {}, False
                    for field in ('readActions', 'writeActions'):
                        declared = control.get(field)
                        if isinstance(declared, list) and declared:
                            actions[field] = list(declared)
                        elif preference_keys:
                            # A browser-local control never inherits page actions.
                            actions[field], bridged = list(_BRIDGE_ACTIONS[field]), True
                        elif isinstance(declared, list):
                            actions[field] = []
                        else:
                            actions[field] = list(page.get(field) or [])
                    if bridged:
                        scope = control.get('scope') or 'This browser'
                        storage = storage or 'This browser'
                    entry = {
                        'id': cid,
                        'label': label,
                        'breadcrumbs': crumbs,
                        'pageId': page_id,
                        'categoryId': cat_id,
                        'categoryTitle': cat_title,
                        'parent': page_parent,
                        **({'tab': page_tab} if page_tab else {}),
                        'scope': scope,
                        **({'storage': storage} if storage else {}),
                        **({'preferenceKeys': list(preference_keys)} if bridged else {}),
                        'keywords': list(control.get('keywords') or []),
                        **actions,
                    }
                    entries.append(_complete_actions(entry))
        grouped_categories.append({'id': cat_id, 'title': cat_title, 'pages': cat_pages})

    # Preserve semantic host breadcrumb targets if the client catalog didn't emit them under exact IDs.
    if 'sign-in-password' not in seen:
        desktop = next((row for pid in ('remote-sign-in', 'desktop', 'computers', 'install-app')
                        for row in entries if row['id'] == pid), None)
        base_crumbs = list(desktop['breadcrumbs']) if desktop else ['Settings', 'Computers & connections', 'Sign-in from other devices']
        seen.add('sign-in-password')
        entries.append(_complete_actions({
            'id': 'sign-in-password',
            'label': 'Set a password',
            'breadcrumbs': [*base_crumbs, 'Set a password'],
            'pageId': desktop['pageId'] if desktop else 'remote-sign-in',
            'scope': 'app',
            'keywords': ['password', 'sign in', 'remote'],
            'readActions': [],
            'writeActions': [],
        }))

    if 'registries.bash-command-safety' not in seen:
        registries = next((row for row in entries if row['id'] == 'registries'), None)
        seen.add('registries.bash-command-safety')
        entries.append(_bash_command_safety_entry(registries))

    notifications = next((row for row in entries if row['id'] == 'notifications'), None)
    if notifications and 'notifications.delivery-actions' not in seen:
        seen.add('notifications.delivery-actions')
        entries.append(_notification_delivery_entry(notifications))

    for target in NON_SETTINGS_NAVIGATION_TARGETS:
        if target['id'] not in seen:
            seen.add(target['id'])
            entries.append(_complete_actions(copy.deepcopy(target)))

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
        # Only page IDs are compared with GLOBAL_PAGES. Labels, controls,
        # non-Settings targets and storage contracts are not checked here.
        'coverage': 'settings_page_ids',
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
            entries = [_complete_actions(dict(row)) if isinstance(row, dict) else row for row in raw_entries] if isinstance(raw_entries, list) else raw_entries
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


def _cited_actions(text, registered):
    """Registered action names (or ``family.*`` wildcards) mentioned in prose."""
    cited = {name for name in registered
             if '.' in name and re.search(rf'(?<![\w.]){re.escape(name)}(?!\w|\.\w)', text)}
    for family in re.findall(r'(?<![\w.])([A-Za-z][\w.]*)\.\*', text):
        if any(name.startswith(family + '.') for name in registered):
            cited.add(family + '.*')
    return sorted(cited)


def action_coverage_violations(entries, registered_actions):
    """Return ``(entry_id, side, problem)`` for incomplete or dishonest action coverage."""
    registered = set(registered_actions)
    violations = []
    for entry in entries:
        justifications = entry.get('emptyActionJustifications') or {}
        for side, field in (('read', 'readActions'), ('write', 'writeActions')):
            actions = entry.get(field)
            if actions:
                violations += [(entry['id'], side, f'unregistered action: {name}')
                               for name in actions if name not in registered]
                continue
            item = justifications.get(side)
            if not (isinstance(item, dict)
                    and isinstance(item.get('code'), str) and item['code'].strip()
                    and isinstance(item.get('reason'), str) and len(item['reason'].strip()) >= 12):
                violations.append((entry['id'], side, 'missing justification'))
                continue
            cited = _cited_actions(f"{item['code']} {item['reason']}", registered)
            if cited:
                violations.append((entry['id'], side, f"justification cites registered action: {', '.join(cited)}"))
    return violations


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
    """Compact route orientation for bounded overviews.

    The grouped hierarchy, controls, advanced groups and navigation targets are
    served once, on demand, by ``/settings/catalog``.
    """
    view = state.get('view', {})
    revision, entries, _, _, _, _, reconciliation = _current_catalog_bundle()
    pages = {entry['pageId']: entry for entry in entries
             if entry['pageId'] in GLOBAL_PAGES and entry['id'] == entry['pageId']}
    raw_page = next((p for p in view.get('settingsExpanded', []) if p in GLOBAL_PAGES or p in LEGACY_PAGE_REDIRECTS), 'ai-connections')
    active_page = LEGACY_PAGE_REDIRECTS.get(raw_page, raw_page)
    active = pages.get(active_page)
    return {
        'surface': 'canvas' if state.get('canvas', {}).get('kind') == 'settings' and state.get('canvas', {}).get('open') and not view.get('canvasDraft', {}).get('library') and view.get('panel') not in {'settings', 'appearance'} else 'dialog' if view.get('panel') in {'settings', 'appearance'} else 'closed',
        'page': active_page,
        'breadcrumbs': list(active['breadcrumbs']) if active else ['Settings'],
        'pages': [{'id': key, 'title': entry['label'],
                   **({'category': entry['categoryTitle']} if entry.get('categoryTitle') else {}),
                   **({'parent': entry['parent']} if entry.get('parent') else {})}
                  for key, entry in pages.items()],
        'chatPages': CHAT_PAGES,
        'catalogRevision': revision,
        'reconciliation': {key: reconciliation[key] for key in ('status', 'stale', 'coverage')},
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
