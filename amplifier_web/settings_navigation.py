"""Discover client-owned Settings labels and preserve supported deep links."""
import copy
from functools import lru_cache
import hashlib
import json
from pathlib import Path

CATALOG_PATH = Path(__file__).parent / 'static' / 'settings-catalog.json'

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
    'desktop': ('Computers & connections', 'Devices & apps'),
    'routing': ('Advanced', 'Model rules'),
    'providers': ('Advanced', 'Provider configuration'),
    'testing': ('Advanced', 'Environments'),
    'external-agents': ('Advanced', 'External agents'),
    'app-bundles': ('Advanced', 'Bundles'),
    'defaults': ('Advanced', 'Performance & runtime'),
    'diagnostics': ('Advanced', 'Troubleshooting & diagnostics'),
}


def _fallback_entries():
    entries = [{'id': page, 'label': labels[-1], 'breadcrumbs': ['Settings', *labels],
                'pageId': page, 'scope': 'app', 'readActions': [], 'writeActions': []}
               for page, labels in _FALLBACK_PAGES.items()]
    for identity, label, page, scope, reads, writes in (
        ('chat-width', 'Chat width', 'appearance', 'device', ['appearance.preferences.read'], ['appearance.preferences.update']),
        ('plan-location', 'Plan location', 'appearance', 'device', ['appearance.preferences.read'], ['appearance.preferences.update']),
        ('reasoning-effort', 'Reasoning effort', 'ai-connections', 'app', [], []),
        ('automatic-cleanup', 'Automatic cleanup', 'storage', 'app', [], []),
        ('phone-notifications', 'Phone notifications', 'notifications', 'app', [], []),
        ('pinned-workspaces', 'Pinned workspaces', 'workspaces', 'device', [], ['view.update']),
        ('sign-in-password', 'Set a password', 'desktop', 'app', [], []),
    ):
        entries.append({'id': identity, 'label': label,
                        'breadcrumbs': ['Settings', *_FALLBACK_PAGES[page], label],
                        'pageId': page, 'scope': scope, 'readActions': reads, 'writeActions': writes})
    entries.append({'id': 'memory', 'label': 'Memory & past work', 'pageId': 'chat-memory',
                    'breadcrumbs': ['Chat options', 'Advanced', 'Memory & past work'],
                    'scope': 'workspace', 'readActions': ['memory.status'],
                    'writeActions': ['memory.configure']})
    return entries


def _slug(value):
    text = ''.join(ch.lower() if ch.isalnum() else '-' for ch in str(value or ''))
    return '-'.join(part for part in text.split('-') if part) or 'item'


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
        return ['Settings', top_cat, *ancestors, page['title']]

    for category in categories:
        if not isinstance(category, dict):
            raise ValueError('Invalid settings catalog category')
        cat_title = category.get('title')
        pages = category.get('pages')
        if not isinstance(cat_title, str) or not cat_title or not isinstance(pages, list):
            raise ValueError('Invalid settings catalog category')
        for page in pages:
            if not isinstance(page, dict):
                raise ValueError('Invalid settings catalog page')
            page_id = page.get('id')
            page_title = page.get('title')
            if not isinstance(page_id, str) or not page_id or not isinstance(page_title, str) or not page_title:
                raise ValueError('Invalid settings catalog page')
            page_crumbs = _page_breadcrumbs(cat_title, page)
            if page_id not in seen:
                seen.add(page_id)
                entries.append({
                    'id': page_id,
                    'label': page_title,
                    'breadcrumbs': list(page_crumbs),
                    'pageId': page_id,
                    'scope': page.get('scope') if isinstance(page.get('scope'), str) and page.get('scope') else 'app',
                    'keywords': list(page.get('keywords') or []),
                    'readActions': list(page.get('readActions') or []),
                    'writeActions': list(page.get('writeActions') or []),
                })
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
                    entries.append({
                        'id': cid,
                        'label': label,
                        'breadcrumbs': crumbs,
                        'pageId': page_id,
                        'scope': control.get('scope') if isinstance(control.get('scope'), str) and control.get('scope') else (
                            page.get('scope') if isinstance(page.get('scope'), str) and page.get('scope') else 'app'),
                        'keywords': list(control.get('keywords') or []),
                        'readActions': list(control.get('readActions') or page.get('readActions') or []),
                        'writeActions': list(control.get('writeActions') or page.get('writeActions') or []),
                    })
    # Preserve semantic host breadcrumb targets if the client catalog didn't emit them under exact IDs.
    if 'sign-in-password' not in seen:
        desktop = next((row for pid in ('desktop', 'computers', 'install-app')
                        for row in entries if row['id'] == pid), None)
        base_crumbs = list(desktop['breadcrumbs']) if desktop else ['Settings', 'Computers & connections', 'Devices & apps']
        seen.add('sign-in-password')
        entries.append({
            'id': 'sign-in-password',
            'label': 'Set a password',
            'breadcrumbs': [*base_crumbs, 'Set a password'],
            'pageId': desktop['pageId'] if desktop else 'desktop',
            'scope': 'app',
            'keywords': ['password', 'sign in', 'remote'],
            'readActions': [],
            'writeActions': [],
        })
    if 'memory' not in seen:
        seen.add('memory')
        entries.append({
            'id': 'memory',
            'label': 'Memory & past work',
            'breadcrumbs': ['Chat options', 'Advanced', 'Memory & past work'],
            'pageId': 'chat-memory',
            'scope': 'workspace',
            'keywords': ['memory', 'recall', 'past work'],
            'readActions': ['memory.status'],
            'writeActions': ['memory.configure'],
        })
    return entries


@lru_cache(maxsize=2)
def _load_catalog(path, stamp):
    source = 'client'
    try:
        value = json.loads(Path(path).read_text(encoding='utf-8')) if stamp else None
        if isinstance(value, dict) and isinstance(value.get('categories'), list):
            entries = _entries_from_categories(value)
        else:
            entries = value.get('entries') if isinstance(value, dict) else value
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
    except (OSError, ValueError, TypeError):
        entries = _fallback_entries()
        source = 'fallback'
    revision = hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()
    return revision, entries, source


def settings_catalog(query=None):
    """Fast local discovery; no provider call, runtime hydration or credentials."""
    if query is not None and (not isinstance(query, str) or len(query) > 500):
        raise ValueError('Settings query must be text of up to 500 characters.')
    try:
        info = CATALOG_PATH.stat()
        stamp = info.st_mtime_ns, info.st_size
    except OSError:
        stamp = None
    revision, entries, source = _load_catalog(str(CATALOG_PATH), stamp)
    terms = (query or '').casefold().split()
    matches = [row for row in entries if all(term in json.dumps(row, ensure_ascii=False).casefold()
                                             for term in terms)]
    return {'revision': revision, 'source': source,
            'entries': copy.deepcopy(matches), 'total': len(matches)}


def catalog_entries(query=None):
    return settings_catalog(query)['entries']


def resolve_breadcrumb(target_id):
    row = next((entry for entry in catalog_entries() if entry['id'] == target_id), None)
    return ' → '.join(row['breadcrumbs']) if row else 'Settings'

CHAT_PAGES = {'conversation': 'session-details', 'runtime': 'chat-advanced',
              'loaded-modules': 'chat-models', 'share-bundle': 'chat-models', 'recall': 'chat-memory'}

def route_legacy(state, patch):
    if patch.get('panel', state.get('view', {}).get('panel')) not in {'settings', 'appearance'}:
        return patch
    if 'image-generation' in patch.get('settingsExpanded', []):
        patch = {**patch, 'settingsExpanded': ['ai-connections']}
    page = next((p for p in patch.get('settingsExpanded', []) if p in CHAT_PAGES or p in {'outputs', 'publishing'}), None)
    if page in CHAT_PAGES:
        return {**patch, 'panel': CHAT_PAGES[page], 'settingsExpanded': [], 'settingsCanvas': False}
    if page in {'outputs', 'publishing'}:
        return {**patch, 'panel': None, 'settingsExpanded': [], 'settingsCanvas': False,
                'canvasDraft': {**state.get('view', {}).get('canvasDraft', {}), 'library': True, 'delivery': page}}
    return patch

# Supported deep-link IDs are a host validation boundary, not another label or
# navigation inventory. Presentation comes only from the selected client catalog.
GLOBAL_PAGES = (
    'chat-input', 'ai-connections', 'external-agents', 'appearance', 'instance-branding',
    'smart-tools', 'workspaces', 'workspace-starters', 'voice', 'access-approvals',
    'notifications', 'privacy', 'permissions', 'desktop', 'diagnostics', 'history',
    'storage', 'testing', 'updates', 'advanced', 'providers', 'routing', 'app-bundles',
    'add-bundles', 'defaults', 'registries', 'tool-connections', 'custom-appearance',
    'repair', 'reset', 'ready-conversations', 'automation', 'install-app', 'remote-sign-in')

def settings_state(state):
    view = state.get('view', {})
    pages = {}
    for entry in catalog_entries():
        if entry['pageId'] in GLOBAL_PAGES and entry['id'] == entry['pageId']:
            pages[entry['pageId']] = entry['label']
    return {'surface':'canvas' if state.get('canvas', {}).get('kind') == 'settings' and state.get('canvas', {}).get('open') and not view.get('canvasDraft', {}).get('library') and view.get('panel') not in {'settings', 'appearance'} else 'dialog' if view.get('panel') in {'settings','appearance'} else 'closed',
            'page':next((p for p in view.get('settingsExpanded', []) if p in GLOBAL_PAGES), 'ai-connections'),
            'pages':[{'id':key,'title':value} for key,value in pages.items()],
            'chatPages':CHAT_PAGES, 'setupStep':view.get('setupJourney'),
            **({'setupGuide': 'Ask what the user wants to work on. Offer to finish settings, then an optional tour: file attachments, Canvas outputs, workspaces and pins, plans and Chat overview, dictation or voice, and images. Demonstrate only chosen features. Explain changes and any paid or external action first. Offer to skip to a new chat. Credentials must be entered privately in Settings.'} if view.get('setupJourney') == 'assisted' else {})}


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
