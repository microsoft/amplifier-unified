"""Client-local setup for a chat that does not exist until its first submission."""
import copy
import json
import shutil
from pathlib import Path

from jsonschema import ValidationError, validate
from .managed_chats import LOCATION, is_managed
from .host.config import write_private

SELECTION = {'type': 'object', 'properties': {
    'instance': {'type': 'string', 'maxLength': 200},
    'model': {'type': 'string', 'maxLength': 500},
    'effort': {'type': 'string', 'maxLength': 100}}, 'additionalProperties': False}
SETUP = {'type': 'object', 'properties': {
    'location': LOCATION,
    'title': {'type': 'string', 'maxLength': 200},
    'workspace': {'type': 'string', 'maxLength': 4000},
    'externalAgentId': {'type': 'string', 'minLength': 1, 'maxLength': 100},
    'externalAgentIds': {'type': 'array', 'items': {'type': 'string', 'minLength': 1, 'maxLength': 100},
                         'uniqueItems': True},
    'includeLocalAgent': {'type': 'boolean'},
    'bundle': {'type': 'string', 'maxLength': 2000},
    'selection': SELECTION}, 'additionalProperties': False}
# One saved new-chat default, exactly as save_new_chat_default() writes it.
DEFAULT_ENTRY = {'type': 'object', 'properties': {
    'selection': {**SELECTION, 'required': ['instance', 'model'], 'properties': {
        key: {**value, 'pattern': r'\S'} for key, value in SELECTION['properties'].items()}},
    'connectionKey': {'type': 'string', 'minLength': 1}},
    'required': ['selection', 'connectionKey'], 'additionalProperties': False}


def defaults(state):
    view = state.get('view', {})
    surface = view.get('workSurface', 'chat')
    workspace_id = (view.get('workWorkspaceId') if surface == 'workspace'
                    else state.get('selectedWorkspaceId') if surface == 'chat' else None)
    workspace = next((w for w in state.get('workspaces', [])
                      if w['id'] == workspace_id
                      and not w.get('archived')
                      and w.get('available', True) is not False), {})
    path = workspace.get('path') or ''
    return {'title': '', 'workspace': path, 'location': {'kind': 'workspace' if path else 'managed'},
            'bundle': '', 'selection': {}}


def validate_setup(value):
    validate(value, SETUP)
    return copy.deepcopy(value)


def open_draft(service, args):
    state = service.state
    setup = copy.deepcopy(state['view'].get('newSessionDraft') or defaults(state))
    # Returning to an unsent chat preserves its explicit choice. Starting from a
    # chat or browser uses that visible context, never a hidden global folder.
    if state.get('selectedSessionId') or state['view'].get('workSurface', 'chat') != 'chat':
        location = defaults(state)
        setup.update(workspace=location['workspace'], location=location['location'])
    if 'location' in args:
        setup['location'] = copy.deepcopy(args['location'])
    if 'workspace' in args:
        setup['workspace'] = args['workspace']
        if 'location' not in args:
            setup['location'] = {'kind': 'workspace'}
    if is_managed(setup):
        setup['workspace'] = ''
    state['selectedSessionId'] = None
    # A draft has no Canvas scope; saved artifacts and tabs remain in the chat.
    from .canvas_library import empty
    empty(state)
    state['view']['canvasFocused'] = False
    state['view'].update(newSessionDraft=setup, panel=None, toolbarMenuOpen=False,
                         composerModel={}, composerBundle={})
    client = service.clients.record()
    state['view']['draft'] = client.get('drafts', {}).get('', '') if client else state['view'].get('newChatText', '')


def selection(value):
    """An incomplete choice remains editable, but cannot silently use a different model."""
    validate(value, SELECTION)
    result = {key: item.strip() for key, item in value.items() if item.strip()}
    if value and (not result.get('instance') or not result.get('model')):
        raise ValueError('Choose a provider and model, or use the bundle default.')
    return result


def initial_model(state, args, workspace, bundle):
    """Keep the resolved draft label until the first runtime report arrives.

    This is presentation evidence, not a model pin or proof of worker readiness.
    Only the matching draft context may contribute; configuration changes clear
    this cache before another conversation can inherit it.
    """
    key = json.dumps(['' if is_managed(args) else workspace, args.get('bundle') or '']
                     + (['managed'] if is_managed(args) else []),
                     separators=(',', ':'), ensure_ascii=False)
    defaults = state.get('draftDefaults', {}).get(key, {})
    if defaults.get('phase') != 'ready' or defaults.get('bundle') != bundle:
        return {}
    effective = args.get('selection') or defaults.get('effective') or {}
    result = {key: effective[key] for key in ('instance', 'model', 'effort')
              if isinstance(effective.get(key), str) and effective[key]}
    if not result.get('instance') or not result.get('model'):
        return {}
    provider = next((row for row in defaults.get('providers', [])
                     if row.get('id') == result['instance']), {})
    def provider_type(row):
        return row.get('info', {}).get('id') or row.get('module') or row.get('id')
    label = provider.get('info', {}).get('display_name') or provider_type(provider) or result['instance']
    if provider and sum(provider_type(row) == provider_type(provider) for row in defaults.get('providers', [])) > 1:
        label += f" ({result['instance']})"
    result['providerLabel'] = label
    return result


def initial_model_for_selection(state, args, workspace, bundle, selected, *, home=None, global_only=False):
    """Build presentation evidence for an explicit or persistent new-chat default selection."""
    from_draft = initial_model(state, {**args, 'selection': selected}, workspace, bundle)
    if from_draft:
        return from_draft
    result = {key: selected[key] for key in ('instance', 'model', 'effort')
              if isinstance(selected.get(key), str) and selected[key]}
    if not result.get('instance') or not result.get('model'):
        return {}
    label = result['instance']
    if home is not None:
        try:
            from .setup import SetupManager
            rows = SetupManager(Path(home), global_only=global_only, allow_missing_workspace=True).provider_rows(workspace)
            row = next((item for item in rows if item.get('id') == result['instance']), None)
            if row:
                label = row.get('displayName') or row.get('name') or row.get('module') or result['instance']
        except Exception:
            pass
    result['providerLabel'] = label
    return result


def defaults_path(home):
    return Path(home) / 'new-chat-defaults.json'


def _normalize_workspace_key(workspace):
    if not workspace or not str(workspace).strip():
        return None
    return str(Path(workspace).expanduser().resolve())


class NewChatDefaultsError(ValueError):
    """Saved new-chat defaults exist but cannot be trusted."""


def _invalid(detail):
    return NewChatDefaultsError(
        f'Saved new-chat default settings are invalid ({detail}). '
        'Set or clear the new-chat default to repair them.'
    )


def load_new_chat_defaults(home):
    """Read Unified-owned persistent new-chat-only defaults from disk.

    Only a missing file means "no defaults". Anything unreadable or misshapen
    fails closed, so a damaged choice never turns into another provider.
    """
    try:
        raw = json.loads(defaults_path(home).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {'app': None, 'workspaces': {}}
    except (OSError, ValueError) as exc:
        raise _invalid('the file could not be read') from exc
    if not isinstance(raw, dict):
        raise _invalid('the file is not a settings object')
    workspaces = raw.get('workspaces', {})
    if not isinstance(workspaces, dict):
        raise _invalid('workspace defaults are not a settings object')
    return {'app': raw.get('app'), 'workspaces': workspaces}


def _default_entry(entry, label):
    """Return one saved entry's selection and connection identity, or fail."""
    saved = entry.get('selection') if isinstance(entry, dict) else None
    if not isinstance(saved, dict):
        raise _invalid(f'the {label} default has no selection')
    clean = {key: saved[key].strip() for key in ('instance', 'model', 'effort')
             if isinstance(saved.get(key), str) and saved[key].strip()}
    if not clean.get('instance') or not clean.get('model'):
        raise _invalid(f'the {label} default needs a provider instance and model')
    connection = entry.get('connectionKey')
    if not isinstance(connection, str) or not connection:
        raise _invalid(f'the {label} default has no connection identity')
    try:
        validate(entry, DEFAULT_ENTRY)
    except ValidationError as exc:
        # Name the field only; saved values are never echoed.
        where = '.'.join(str(part) for part in exc.absolute_path) or 'entry'
        raise _invalid(f'the {label} default has a malformed or unexpected field in {where}') from exc
    return clean, connection


def resolve_new_chat_default(home, workspace=None, *, global_only=False):
    """Resolve persistent new-chat-only default without mutating existing chats."""
    data = load_new_chat_defaults(home)
    ws_key = None if global_only else _normalize_workspace_key(workspace)
    app_sel, app_key = (_default_entry(data['app'], 'app') if data['app'] is not None else (None, None))
    ws_sel, ws_conn = (_default_entry(data['workspaces'][ws_key], 'workspace')
                       if ws_key and ws_key in data['workspaces'] else (None, None))
    if ws_sel is not None:
        effective, source, conn_key = ws_sel, 'workspace', ws_conn
    elif app_sel is not None:
        effective, source, conn_key = app_sel, 'app', app_key
    else:
        effective, source, conn_key = None, None, None
    return {
        'app': copy.deepcopy(app_sel),
        'workspace': copy.deepcopy(ws_sel),
        'effective': copy.deepcopy(effective),
        'source': source,
        'workspacePath': ws_key,
        'connectionKey': conn_key,
    }


def public_new_chat_defaults(home, workspace=None, *, global_only=False):
    resolved = resolve_new_chat_default(home, workspace, global_only=global_only)
    return {key: resolved[key] for key in ('app', 'workspace', 'effective', 'source', 'workspacePath')}


def describe_new_chat_defaults(home, workspace=None, *, global_only=False):
    """Published state: the same view, with a read failure shown rather than hidden."""
    try:
        return public_new_chat_defaults(home, workspace, global_only=global_only)
    except NewChatDefaultsError as exc:
        return {'app': None, 'workspace': None, 'effective': None, 'source': None,
                'workspacePath': None if global_only else _normalize_workspace_key(workspace),
                'error': str(exc)}


def validate_new_chat_default(home, workspace, selected, *, global_only=False, expected_connection_key=None):
    """Validate that a persistent new-chat default names an enabled chat-capable provider.

    Fails closed (raises ValueError) if the provider is missing, disabled, not
    chat-enabled, decision-only, or replaced since the default was saved.
    """
    clean = selection(selected)
    if not clean or not clean.get('instance') or not clean.get('model'):
        raise ValueError('Choose an available provider instance and model for the new-chat default.')
    from .setup import SetupManager
    manager = SetupManager(Path(home), global_only=global_only, allow_missing_workspace=True)
    ws = workspace if (workspace and str(workspace).strip()) else str(Path(home))
    rows = manager.provider_rows(ws, ordinary_only=True)
    row = next((item for item in rows if item.get('id') == clean['instance']), None)
    if row is None or not row.get('enabled'):
        raise ValueError(
            f"The configured new-chat default provider '{clean['instance']}' is unavailable or was removed. "
            "Update or clear the new-chat default before starting a new chat."
        )
    if (row.get('config') or {}).get('chat_enabled') is False:
        raise ValueError(
            f"The provider '{clean['instance']}' is not enabled for chat and cannot be used as the new-chat default."
        )
    connection_key = manager.catalog_key({'id': clean['instance']}, ws, binding=True)
    if expected_connection_key and connection_key != expected_connection_key:
        raise ValueError(
            f"The configured new-chat default connection '{clean['instance']}' changed or was replaced. "
            "Update or clear the new-chat default before starting a new chat."
        )
    return clean, connection_key


def save_new_chat_default(home, scope, selected, *, workspace=None):
    """Persist or clear a new-chat-only provider/model default for app or workspace scope.

    This is also the repair path: an unreadable file is kept aside and replaced,
    while other scopes of a readable file are preserved exactly as saved.
    """
    if scope not in {'app', 'workspace'}:
        raise ValueError('scope must be "app" or "workspace".')
    ws_key = None
    if scope == 'workspace':
        if not workspace or not str(workspace).strip() or not Path(workspace).expanduser().is_dir():
            raise ValueError('Choose an existing workspace for a workspace new-chat default.')
        ws_key = _normalize_workspace_key(workspace)
    entry = None
    if selected is not None:
        clean, connection_key = validate_new_chat_default(
            home, ws_key or workspace, selected, global_only=(scope == 'app'))
        entry = {'selection': clean, 'connectionKey': connection_key}
    path = defaults_path(home)
    try:
        data = load_new_chat_defaults(home)
    except NewChatDefaultsError:
        if path.is_file():
            shutil.copyfile(path, path.with_name('new-chat-defaults.corrupt.json'))
        data = {'app': None, 'workspaces': {}}
    if scope == 'app':
        data['app'] = entry
    elif entry is None:
        data['workspaces'].pop(ws_key, None)
    else:
        data['workspaces'][ws_key] = entry
    write_private(path, json.dumps(data, indent=2, sort_keys=True))
    return describe_new_chat_defaults(home, ws_key or workspace, global_only=(scope == 'app' and not workspace))


def definitions(schema, string):
    """Action definitions for persistent new-chat-only provider/model defaults."""
    return {
        'newChat.default.get': (
            'Read the persistent new-chat-only provider/model default for this app and workspace',
            schema({'workspace': string(4000), 'location': LOCATION}, []),
        ),
        'newChat.default.set': (
            'Set or clear the persistent new-chat-only provider/model default without redirecting existing conversations',
            schema({
                'scope': {'enum': ['app', 'workspace']},
                'selection': {'oneOf': [SELECTION, {'type': 'null'}]},
                'workspace': string(4000),
            }, ['scope', 'selection']),
        ),
    }


def inherited_selection_path(home, session_id):
    return Path(home) / 'sessions' / session_id / 'inherited-selection.json'


def normalize_inherited_selection(value):
    """Normalize an established inherited provider/model selection."""
    if not isinstance(value, dict):
        return None
    instance = value.get('instance') or value.get('id')
    if not isinstance(instance, str) or not instance.strip():
        return None
    result = {'instance': instance.strip()}
    model = value.get('model') or value.get('default_model')
    if isinstance(model, str) and model.strip():
        result['model'] = model.strip()
    effort = value.get('effort') or value.get('reasoning_effort')
    if isinstance(effort, str) and effort.strip():
        result['effort'] = effort.strip()
    return result


def load_inherited_selection(home, session_id):
    """Load an existing inherited conversation's established provider/model from disk."""
    if not session_id or '/' in session_id or '\\' in session_id or session_id in {'.', '..'}:
        return None
    path = inherited_selection_path(home, session_id)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return normalize_inherited_selection(raw)


def save_inherited_selection(home, session_id, value):
    """Persist an existing inherited conversation's established provider/model on disk."""
    normalized = normalize_inherited_selection(value)
    if not normalized or not session_id or '/' in session_id or '\\' in session_id or session_id in {'.', '..'}:
        return None
    write_private(inherited_selection_path(home, session_id), json.dumps(normalized, sort_keys=True))
    return normalized


def clear_inherited_selection(home, session_id):
    """Remove an inherited conversation's saved established provider/model on explicit reset/override.

    A failed delete raises: a leftover pin would silently return after restart.
    """
    if not session_id or '/' in session_id or '\\' in session_id or session_id in {'.', '..'}:
        return
    inherited_selection_path(home, session_id).unlink(missing_ok=True)


def native_identity(session):
    return session.get('runtimeSessionId') or session.get('nativeIdentity') or session.get('id')


def _same_bundle(session, recorded):
    """A history record without a bundle cannot contradict the current one."""
    if not recorded:
        return True
    return str(recorded).removeprefix('bundle:') == str(session.get('bundle') or '').removeprefix('bundle:')


def _turn_bundle_matches(session):
    return _same_bundle(session, (session.get('previousTurnSettings') or {}).get('bundle'))


def _report_bundle_matches(session):
    report = session.get('runtimeReport') or {}
    return _same_bundle(session, report.get('root_bundle') or report.get('bundle'))


def history_from_other_bundle(session):
    """Saved history shows this chat has since moved to a different bundle."""
    return not (_turn_bundle_matches(session) and _report_bundle_matches(session))


def inherited_candidate(home, session):
    """The provider an existing unpinned root chat has been using, or None.

    Resident, dormant and pre-upgrade records answer the same way. The pin the
    worker saved beside the chat wins over the record's copy. Evidence that
    predates an explicit choice, reset or bundle change never pins the chat again.
    """
    from .participant_capabilities import capabilities_for
    if (not capabilities_for(session).bundle_config or session.get('deleting') or session.get('_deleting')
            or session.get('sessionKind', 'root') != 'root'
            or session.get('selection') or session.get('pendingModelSelection')
            or session.get('replaceSavedSelection')
            or session.get('pendingBundleSelection')
            or (session.get('bundleReplacement') or {}).get('replaceSavedSelection')
            or (session.get('bundleReplacement') or {}).get('resetModel')):
        return None
    saved = load_inherited_selection(home, native_identity(session)) if home is not None else None
    current = saved or normalize_inherited_selection(session.get('inheritedSelection'))
    if current:
        return current
    # A present but empty selection is an explicit reset to bundle defaults.
    if 'selection' in session:
        return None
    previous = session.get('previousTurnSettings') or {}
    if previous.get('pinned') or (session.get('_previousTurnBinding') or {}).get('pinned'):
        return None
    turn = normalize_inherited_selection(previous.get('selection'))
    if turn and _turn_bundle_matches(session):
        return turn
    report = session.get('runtimeReport') or {}
    # Only a report saved before pins existed is evidence. Later reports pin
    # through accept_report, and only while they describe current settings.
    if session.get('_inheritedTracked') or report.get('selection') or not _report_bundle_matches(session):
        return None
    return normalize_inherited_selection(report.get('effective_selection'))


def establish_inherited(home, session):
    """Keep the derived inherited pin on the session record where it is used."""
    established = inherited_candidate(home, session)
    if established:
        session['inheritedSelection'] = dict(established)
    return established
