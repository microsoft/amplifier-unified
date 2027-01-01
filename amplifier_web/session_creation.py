"""Fresh conversations can inherit reviewed configuration, never execution state."""
import copy
import json
from pathlib import Path
import re
import uuid

from .conversation_participants import native_execution_id
from .errors import AppError
from .host.config import MissingConfiguredEnvironment, as_dict, expand_environment, merge, write_private
from .managed_chats import is_managed
from .runtime_controls import public_config
from .session_identity import native_id
from .shared_settings import settings_paths, read_settings, read_yaml, update_settings, overlay
from amplifier_scheduling.store import fingerprint


def source_settings(service, source, plan):
    """Retain only used session source choices, with shared source precedence.

    Foundation resolves activation specs without replacing mount-plan sources.
    Read the history/config workspace, not a handed-off execution worktree.
    Provider identity/source fields are sufficient; their configs and credentials
    remain owned by the ordinary credential-reference binding mechanism.
    """
    from .host.config import HostConfig, read_config
    from .host.components import declarations
    identity = native_execution_id(source, include_native_identity=False) or source['id']
    scoped = read_yaml(settings_paths(source['workspace'], session_id=identity)['session'])
    selected = HostConfig(service.data_dir, source['workspace'], scoped, service.data_dir).module_sources
    used = {row['module'] for row in declarations(plan) if isinstance(row, dict) and 'module' in row}
    needed = used.intersection(selected)
    if not needed:
        return {}
    # Worker preparation eagerly visits the root and immediate agents only.
    # A source callback is not retained by Foundation's lazy resolver. Settings
    # alone therefore cannot bind a module declared only in a deeper agent or
    # spawn.tools; refuse that special case instead of lazily using its old hint.
    eager = set()
    for node in (plan, *plan.get('agents', {}).values()):
        if isinstance(node, dict):
            rows = [row for kind in ('providers', 'tools', 'hooks') for row in node.get(kind, [])]
            rows += [node.get('session', {}).get(kind) for kind in ('orchestrator', 'context')]
            eager.update(row['module'] for row in rows
                         if isinstance(row, dict) and row.get('source') and 'module' in row)
    if needed - eager:
        raise ValueError('Session module sources without an eager source declaration cannot be inherited; '
                         'Foundation does not retain the source resolver for lazy activation. No task was started.')
    configured = read_config(source['workspace'], home=service.data_dir, session_id=identity)
    result = {}
    modules = {name: copy.deepcopy(value) for name, value in
               configured.settings.get('sources', {}).get('modules', {}).items() if name in needed}
    if modules:
        result['sources'] = {'modules': modules}
    overrides = {name: {'source': copy.deepcopy(row['source'])} for name, row in
                 configured.settings.get('overrides', {}).items()
                 if name in needed and isinstance(row, dict) and 'source' in row}
    if overrides:
        result['overrides'] = overrides
    providers = [{key: copy.deepcopy(row[key]) for key in ('module', 'id', 'instance_id', 'source') if key in row}
                 for row in configured.providers if row.get('module') in needed and row.get('source')]
    if providers:
        result['config'] = {'providers': providers}
    if any(not isinstance(configured.module_sources.get(name), str) or not configured.module_sources[name]
           for name in needed):
        raise ValueError('The source session has an unsupported module source selection; no task was started.')
    # These are declaration sources, not arbitrary strings in shared settings.
    # Keep all three precedence layers while removing verified cache locations.
    from .host.components import portable_module_sources
    portable = portable_module_sources({
        'tools': [{'module': name, 'source': value} for name, value in modules.items()],
        'hooks': [{'module': name, **row} for name, row in overrides.items()],
        'providers': providers}, service.data_dir)
    if modules:
        result['sources']['modules'] = {row['module']: row['source'] for row in portable['tools']}
    if overrides:
        result['overrides'] = {row['module']: {'source': row['source']} for row in portable['hooks']}
    if providers:
        result['config']['providers'] = portable['providers']
    return result



def normalized_controls(controls, selection):
    """Only execution-equivalent representation differences are normalized."""
    value = copy.deepcopy(controls)
    # The selected model is already an authoritative top-level binding; retain
    # one consistent copy for the inherited runtime even before first persist.
    if selection: value['selection'] = copy.deepcopy(selection)
    else: value.pop('selection', None)
    if value.get('mode') is None: value.pop('mode', None)
    if 'budget' in value:
        value['budget'] = {key: item for key, item in value['budget'].items() if item is not None}
        if not value['budget']: value.pop('budget')
    if 'configurator' in value:
        settings = value['configurator']
        if 'disabled' in settings:
            settings['disabled'] = {key: sorted(set(items)) for key, items in settings['disabled'].items() if items}
            if not settings['disabled']: settings.pop('disabled')
        if not settings: value.pop('configurator')
    return value


def configuration_matches(previous, current):
    expected = previous.get('configurationHash')
    return (isinstance(expected, str) and len(expected) == 64
            and all(char in '0123456789abcdef' for char in expected)
            and expected == current.get('configurationHash'))


_ENV_REFERENCE = re.compile(r"\$(?:\{[A-Za-z_][A-Za-z0-9_]*[^}]*\}|[A-Za-z_][A-Za-z0-9_]*)")


def _rebind_managed_workspace(plan, source_workspace, target_workspace):
    """Rebind inherited managed-chat file-access paths from source to target folder."""
    if not isinstance(plan, dict):
        return plan
    source_root = Path(source_workspace).expanduser().resolve()
    target_root = Path(target_workspace).expanduser().resolve()
    if source_root == target_root:
        return plan

    def rebind_path(value):
        if not isinstance(value, str) or not value.strip() or _ENV_REFERENCE.search(value):
            return value
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            return value
        try:
            relative = candidate.resolve().relative_to(source_root)
        except ValueError:
            return value
        return str(target_root if relative == Path('.') else target_root / relative)

    def rebind_list(values):
        return list(dict.fromkeys(rebind_path(item) for item in values))

    def rebind_denied_list(values):
        # Retain original source denials alongside rebound destination paths so a
        # scheduled child can never access a folder its parent was explicitly denied.
        result = []
        for item in values:
            result.append(item)
            rebound = rebind_path(item)
            if rebound != item:
                result.append(rebound)
        return list(dict.fromkeys(result))

    def rebind_paths(value):
        if isinstance(value, str):
            return rebind_path(value)
        if isinstance(value, list):
            return rebind_list(value)
        return value

    def rebind_denied_paths(value):
        if isinstance(value, str):
            rebound = rebind_path(value)
            return [value, rebound] if rebound != value else value
        if isinstance(value, list):
            return rebind_denied_list(value)
        return value

    def rebind_search_target(target):
        if 'allowed_paths' in target:
            target['allowed_paths'] = rebind_paths(target['allowed_paths'])
        if 'denied_paths' in target:
            target['denied_paths'] = rebind_denied_paths(target['denied_paths'])

    def rebind_config(module, cfg):
        if module in {'tool-filesystem', 'tool-apply-patch', 'tool-image'}:
            for key in ('allowed_write_paths', 'allowed_read_paths'):
                if isinstance(cfg.get(key), list):
                    cfg[key] = rebind_list(cfg[key])
            for key in ('denied_write_paths', 'denied_read_paths'):
                if isinstance(cfg.get(key), list):
                    cfg[key] = rebind_denied_list(cfg[key])
        elif module == 'tool-search':
            rebind_search_target(cfg)
            for sub in ('grep', 'glob'):
                if isinstance(cfg.get(sub), dict):
                    rebind_search_target(cfg[sub])
        elif module == 'tool-web' and isinstance(cfg.get('working_dir'), str):
            cfg['working_dir'] = rebind_path(cfg['working_dir'])
        if isinstance(cfg.get('_unified_access_base'), list):
            for entry in cfg['_unified_access_base']:
                if isinstance(entry, dict):
                    rebind_config(module, entry)

    def walk(tools, agents):
        if isinstance(tools, list):
            for tool in tools:
                if isinstance(tool, dict) and isinstance(tool.get('config'), dict):
                    rebind_config(tool.get('module'), tool['config'])
        if isinstance(agents, dict):
            for agent in agents.values():
                if isinstance(agent, dict):
                    walk(agent.get('tools'), agent.get('agents'))

    rebound = copy.deepcopy(plan)
    walk(rebound.get('tools'), rebound.get('agents'))
    return rebound


def _extract_denials(cfg):
    """Return only explicit file/search deny keys from one tool config dict."""
    if not isinstance(cfg, dict):
        return {}
    denied = {}
    for key in ('denied_write_paths', 'denied_read_paths', 'denied_paths'):
        if cfg.get(key):
            denied[key] = copy.deepcopy(cfg[key])
    for sub in ('grep', 'glob'):
        sub_cfg = cfg.get(sub)
        if isinstance(sub_cfg, dict) and sub_cfg.get('denied_paths'):
            denied[sub] = {'denied_paths': copy.deepcopy(sub_cfg['denied_paths'])}
    return denied


def _union_deny_lists(existing, incoming):
    """Merge two deny-only configs, unioning path lists so no denial is dropped."""
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key in ('denied_write_paths', 'denied_read_paths', 'denied_paths'):
            prior = merged.get(key)
            if prior is None:
                merged[key] = copy.deepcopy(value)
            else:
                left = [prior] if isinstance(prior, str) else list(prior)
                right = [value] if isinstance(value, str) else list(value)
                merged[key] = list(dict.fromkeys(left + right))
        elif key in ('grep', 'glob') and isinstance(value, dict):
            merged[key] = _union_deny_lists(merged.get(key, {}), value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


_POLICY_MODULES = ('tool-filesystem', 'tool-apply-patch', 'tool-image', 'tool-search')


def _module_denials(cfg, module):
    """Filter a deny-only config to keys governed by one policy module."""
    if not isinstance(cfg, dict):
        return {}
    if module == 'tool-search':
        keys = ('denied_paths', 'grep', 'glob')
    else:
        keys = ('denied_write_paths', 'denied_read_paths')
    return {key: copy.deepcopy(cfg[key]) for key in keys if cfg.get(key)}


def _inferred_modules(cfg):
    """Return policy modules implied by the deny keys present in a config dict."""
    modules = []
    if any(cfg.get(key) for key in ('denied_write_paths', 'denied_read_paths')):
        modules.append('tool-filesystem')
    if any(cfg.get(key) for key in ('denied_paths', 'grep', 'glob')):
        modules.append('tool-search')
    return modules


def _denied_overrides(settings, *, with_modules=False):
    """Extract only explicit file-access deny lists from session-scope settings (never allowlists)."""
    if not isinstance(settings, dict):
        return ({}, {}) if with_modules else {}
    result = {}
    fs_identities = []
    identity_modules = {}
    configured = merge(as_dict(settings.get('modules')).get('tools') or [],
                       as_dict(settings.get('config')).get('tools') or [])
    for row in configured:
        if not isinstance(row, dict) or row.get('module') not in _POLICY_MODULES:
            continue
        identity = row.get('id') or row.get('instance_id') or row['module']
        if identity not in _POLICY_MODULES:
            mods = identity_modules.setdefault(identity, [])
            if row['module'] not in mods:
                mods.append(row['module'])
        if row.get('module') == 'tool-filesystem' and identity != 'tool-filesystem' and identity not in fs_identities:
            fs_identities.append(identity)
        denied = _extract_denials(row.get('config'))
        if denied:
            result[identity] = {'config': merge(result.get(identity, {}).get('config', {}), denied)}
    overrides = as_dict(settings.get('overrides'))
    for identity, entry in overrides.items():
        cfg = entry.get('config') if isinstance(entry, dict) else None
        denied = _extract_denials(cfg)
        if denied:
            result[identity] = {'config': merge(result.get(identity, {}).get('config', {}), denied)}
            if identity not in _POLICY_MODULES:
                mods = identity_modules.setdefault(identity, [])
                for mod in _inferred_modules(denied):
                    if mod not in mods:
                        mods.append(mod)
    # Named tool-filesystem declarations in settings also restrict patch/image/search
    # tools in the owner even if a fresh bundle omits that named instance. Mirror their
    # file denials onto tool-filesystem so fresh composition cannot drop them.
    for identity in fs_identities:
        entry = result.get(identity)
        if not isinstance(entry, dict):
            continue
        fs_denied = _module_denials(entry.get('config', {}), 'tool-filesystem')
        if fs_denied:
            base = result.get('tool-filesystem', {}).get('config', {})
            result['tool-filesystem'] = {'config': _union_deny_lists(base, fs_denied)}
    if with_modules:
        return result, {name: mods for name, mods in identity_modules.items() if name in result}
    return result


def _rebind_denied_overrides(denied, source_workspace, target_workspace):
    """Preserve resolved source denials alongside rebound destination denials when folders differ."""
    source_root = Path(source_workspace).expanduser().resolve()
    target_root = Path(target_workspace).expanduser().resolve()
    if source_root == target_root:
        return copy.deepcopy(denied)

    def rebind_entry(item):
        if not isinstance(item, str) or not item.strip():
            return [item]
        try:
            expanded = expand_environment(item)
        except MissingConfiguredEnvironment as exc:
            raise AppError(
                f'Cannot preserve scheduled file-access denial with unset environment variable: {exc}',
                409,
                code='scheduled_precondition_failed',
            ) from None
        if not isinstance(expanded, str):
            return [item]
        candidate = Path(expanded or '.').expanduser()
        if candidate.is_absolute():
            resolved = candidate.resolve()
            entries = [expanded]
        else:
            resolved = (source_root / candidate).resolve()
            entries = [str(resolved)]
        try:
            relative = resolved.relative_to(source_root)
        except ValueError:
            return entries
        rebound = str(target_root if relative == Path('.') else target_root / relative)
        if rebound not in entries:
            entries.append(rebound)
        return entries

    def rebind_value(value):
        if isinstance(value, str):
            entries = rebind_entry(value)
            return entries[0] if len(entries) == 1 else entries
        if isinstance(value, list):
            result = []
            for item in value:
                result.extend(rebind_entry(item))
            return list(dict.fromkeys(result))
        return copy.deepcopy(value)

    def rebind_cfg(cfg):
        out = {}
        for key, value in cfg.items():
            if key in ('denied_write_paths', 'denied_read_paths', 'denied_paths'):
                out[key] = rebind_value(value)
            elif key in ('grep', 'glob') and isinstance(value, dict):
                out[key] = rebind_cfg(value)
            else:
                out[key] = copy.deepcopy(value)
        return out

    return {identity: {'config': rebind_cfg(entry['config'])} for identity, entry in denied.items()}


def _validate_denied_environment(denied):
    """Fail closed before creation if a denial path references an unset environment variable."""
    def check_value(value):
        if isinstance(value, str) and value.strip():
            try:
                expand_environment(value)
            except MissingConfiguredEnvironment as exc:
                raise AppError(
                    f'Cannot preserve scheduled file-access denial with unset environment variable: {exc}',
                    409,
                    code='scheduled_precondition_failed',
                ) from None
        elif isinstance(value, list):
            for item in value:
                check_value(item)

    def check_cfg(cfg):
        for key, value in cfg.items():
            if key in ('denied_write_paths', 'denied_read_paths', 'denied_paths'):
                check_value(value)
            elif key in ('grep', 'glob') and isinstance(value, dict):
                check_cfg(value)

    for entry in denied.values():
        if isinstance(entry, dict) and isinstance(entry.get('config'), dict):
            check_cfg(entry['config'])


def scheduled_controls(service, source, *, selection):
    """Copy only lightweight user controls and per-chat file denials, never compiled mount plans."""
    identity = native_execution_id(source, include_native_identity=False) or source['id']
    state_path = service.data_dir / 'sessions' / identity / 'control-state.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    controls = {key: copy.deepcopy(state[key]) for key in ('configurator', 'mode', 'budget') if key in state}
    if 'capacity' in state:
        controls['capacity'] = {**copy.deepcopy(state['capacity']), 'revision': 0}
    chosen = copy.deepcopy(selection)
    result = {'selection': chosen, 'controls': normalized_controls(controls, chosen)}
    session_file = settings_paths(source['workspace'], session_id=native_id(source), global_only=is_managed(source))['session']
    denied, denied_modules = _denied_overrides(read_yaml(session_file), with_modules=True)
    if denied:
        _validate_denied_environment(denied)
        result['deniedOverrides'] = denied
        result['sourceWorkspace'] = source['workspace']
        if denied_modules:
            result['deniedModules'] = denied_modules
    return result


def _project_host_policy(service, session, plan):
    """Project the destination's canonical host file-access policy onto an unmounted plan."""
    if not isinstance(plan, dict):
        return plan
    workspace = session.get('workspace')
    if not workspace or not Path(workspace).expanduser().exists():
        return plan
    execution_workspace = session.get('workingDirectory') or workspace
    if not Path(execution_workspace).expanduser().exists():
        execution_workspace = workspace
    identity = native_execution_id(session) or session['id']
    from types import SimpleNamespace
    from .host.config import read_config
    from .host.session import _apply_host_policy, _expand_module_configuration, _retire_control_plan
    config = read_config(
        workspace,
        home=service.data_dir,
        session_id=identity,
        global_only=is_managed(session),
        owner_session_id=session['id'],
    )
    projected = copy.deepcopy(plan)
    bundle = SimpleNamespace(
        tools=projected.get('tools') or [],
        hooks=projected.get('hooks') or [],
        agents=projected.get('agents') or {},
        context=projected.get('context') or {},
        _pending_context={},
    )
    bundle = _retire_control_plan(bundle)
    bundle = _apply_host_policy(bundle, config, execution_workspace=execution_workspace)
    if 'tools' in projected:
        projected['tools'] = _expand_module_configuration(bundle.tools)
    if 'hooks' in projected:
        projected['hooks'] = bundle.hooks
    if 'agents' in projected:
        projected['agents'] = _expand_module_configuration(bundle.agents)
    if 'context' in projected:
        projected['context'] = bundle.context
    return projected


def template(service, source):
    identity = native_execution_id(source, include_native_identity=False) or source['id']
    directory = service.data_dir / 'sessions' / identity
    effective = directory / 'effective-configuration.json'
    override = directory / 'configuration.json'
    path = effective if effective.exists() else override
    if not path.exists():
        raise ValueError('Prepare the source configuration before inheriting it')
    plan = json.loads(path.read_text())
    if path == override:
        plan = _project_host_policy(service, source, plan)
    from .host.hook_config import omit_inherited_literals
    diagnostics = omit_inherited_literals(plan)
    state_path = directory / 'control-state.json'
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    # Never inherit task/goal/history, usage, receipts, active jobs or approvals.
    controls = {key: copy.deepcopy(state[key]) for key in ('selection', 'configurator', 'mode', 'budget') if key in state}
    if 'capacity' in state:
        controls['capacity'] = {**copy.deepcopy(state['capacity']), 'revision': 0}
    selection = copy.deepcopy(source.get('selection') or controls.get('selection'))
    location = {'location': {'kind': 'managed'}} if is_managed(source) else {}
    config = {**location, 'workspace': source.get('workingDirectory') or source['workspace'], 'bundle': source['bundle'],
              'selection': selection, 'plan': plan, 'controls': controls}
    sources = source_settings(service, source, plan)
    if sources:
        config['sourceSettings'] = sources
    from .host.components import portable_module_sources
    config['plan'] = plan = portable_module_sources(plan, service.data_dir)
    config['controls'] = normalized_controls(controls, selection)
    return config, {**location, **diagnostics, 'workspace': config['workspace'], 'bundle': config['bundle'],
                    'selection': public_config(selection), 'configurationHash': fingerprint(config)}


def _require_fresh_identity(
    service,
    identity,
    *,
    workspace=None,
    label='conversation',
    reserved_token=None,
):
    """Ensure a newly supplied conversation or execution ID is a fresh canonical UUID."""
    from .managed_deletion import removed
    if removed(service.db, identity, workspace):
        if label == 'conversation':
            raise ValueError('This conversation was permanently deleted. Start a new chat instead.')
        raise ValueError('This execution session ID was permanently deleted. Choose a new ID instead.')
    if not identity:
        return
    try:
        canonical = isinstance(identity, str) and str(uuid.UUID(identity)) == identity
    except ValueError:
        canonical = False
    if not canonical:
        if label == 'conversation':
            raise ValueError('Use a canonical UUID for a new conversation')
        raise ValueError('Use a canonical UUID for executionSessionId')
    reserved = getattr(service, '_reserved_session_ids', None)
    if isinstance(reserved, dict) and identity in reserved and reserved[identity] is not reserved_token:
        if label == 'conversation':
            raise ValueError('This conversation identity already exists; reuse the original creation command receipt')
        raise ValueError('This execution session ID is already in use.')
    from .session_files import amplifier_home
    native_exists = any((amplifier_home() / 'projects').glob('*/sessions/' + identity))
    resident_exists = any(
        identity in {
            row.get('id'),
            row.get('runtimeSessionId'),
            row.get('nativeIdentity'),
            native_execution_id(row),
        }
        for row in service.state['sessions']
    )
    if (
        native_exists
        or (service.data_dir / 'sessions' / identity).exists()
        or resident_exists
        or (getattr(service, 'directory', None) is not None and service.directory.contains(identity))
    ):
        if label == 'conversation':
            raise ValueError('This conversation identity already exists; reuse the original creation command receipt')
        raise ValueError('This execution session ID is already in use.')


def prepare(service, args, origin, caller_session_id, *, prepared_identity=None, reserved_token=None):
    from .collaboration import CREATION
    if creation := CREATION.get():
        receipt = service.collaboration.receipt(creation[4]['requestId'])
        if reason := service.collaboration.creation_guard(receipt):
            raise ValueError(reason)
    identity = args.get('id') or prepared_identity
    _require_fresh_identity(
        service,
        identity,
        workspace=args.get('workspace'),
        label='conversation',
        reserved_token=reserved_token,
    )
    exec_id = args.get('executionSessionId')
    if exec_id is not None:
        if (args.get('externalAgentId') or args.get('externalAgentIds')) and not args.get('includeLocalAgent'):
            raise ValueError('External chats bind their remote execution session automatically.')
        _require_fresh_identity(
            service,
            exec_id,
            workspace=args.get('workspace'),
            label='execution',
            reserved_token=reserved_token,
        )
    if any(row.get('_deleting') and not row.get('_deleting_preserve_workspace') and row.get('workspace') == args.get('workspace') for row in service.state['sessions']):
        raise ValueError('This chat folder is being deleted. Start a new chat instead.')
    scheduled = args.get('scheduledRun')
    if scheduled:
        if origin != 'scheduler':
            raise ValueError('Scheduled creation is reserved for the owning scheduler')
        from .scheduled_destinations import creation_guard
        source_id = scheduled['sessionId']
        creation_guard(service.schedules, source_id, scheduled['runId'], identity)
        source = service._session(source_id)
        return scheduled_controls(service, source, selection=args.get('selection'))
    inheritance = args.get('inheritConfiguration')
    if not inheritance: return None
    source_id = inheritance['sessionId']
    if origin not in {'ui', 'user'} and source_id != caller_session_id:
        raise ValueError('Configuration inheritance belongs to the calling conversation')
    source = service._session(source_id)
    if source.get('configurationBusy') or source.get('fileAccessPending'):
        raise ValueError('Source configuration is changing; review it again')
    config, summary = template(service, source)
    if not configuration_matches(inheritance, summary):
        raise ValueError('The reviewed source configuration changed; preview again')
    if args.get('selection') and args['selection'] != config['selection']:
        raise ValueError('The explicit model selection must match the reviewed inherited configuration')
    # Managed inheritance copies reviewed configuration, never the source's
    # files directory. session.create allocates a fresh folder for its identity.
    managed = is_managed(config)
    if (is_managed(args) != managed or args.get('bundle') != config['bundle']
            or (bool(args.get('workspace', '').strip()) if managed else args.get('workspace') != config['workspace'])):
        raise ValueError('The new conversation must use the reviewed location and bundle')
    return config


def apply(service, target, config):
    if config is None: return
    identity = native_execution_id(target, include_native_identity=False) or target['id']
    directory = service.data_dir / 'sessions' / identity
    if 'plan' in config:
        sources = config.get('sourceSettings')
        if sources:
            from .host.config import HostConfig, read_config, merge
            # Use the ordinary session path: qualification and workers both read it.
            path = settings_paths(target['workspace'], session_id=identity)['session']
            def inherit(current):
                result = overlay(current, sources)
                if sources.get('config', {}).get('providers'):
                    result['config']['providers'] = merge(current.get('config', {}).get('providers', []),
                                                           sources['config']['providers'])
                return result
            update_settings(path, inherit)
            configured = read_config(target['workspace'], home=service.data_dir, session_id=identity)
            # Provider lists merge by instance in shared settings; a new/different
            # destination provider source can still outrank a sources.modules choice.
            # Refuse before writing the execution plan, never quietly execute it.
            expected = HostConfig(service.data_dir, target['workspace'], sources, service.data_dir).module_sources
            if any(configured.module_sources.get(name) != value for name, value in expected.items()):
                raise ValueError('The new conversation cannot preserve the reviewed module sources; no task was started.')
        # The existing configuration override/restore mechanism owns these files.
        from .host.components import portable_module_sources
        plan = portable_module_sources(config['plan'], service.data_dir)
        if is_managed(target) and config.get('workspace') and target.get('workspace'):
            plan = _rebind_managed_workspace(plan, config['workspace'], target['workspace'])
        write_private(directory / 'configuration.json', json.dumps(plan))
    if config.get('deniedOverrides'):
        denied = copy.deepcopy(config['deniedOverrides'])
        if config.get('sourceWorkspace') and target.get('workspace'):
            denied = _rebind_denied_overrides(denied, config['sourceWorkspace'], target['workspace'])
        # Session-scope overrides replace lower-scope keys, and named instance overrides
        # replace module-level overrides at mount time. Union inherited global/workspace
        # deny lists (and applicable module-level denials for named instances) so copying
        # per-chat denials can never shadow broader deny rules.
        inherited_denied, inherited_modules = _denied_overrides(
            read_settings(target['workspace'], global_only=is_managed(target)),
            with_modules=True,
        )
        for name, mods in inherited_modules.items():
            if name not in denied and any(_module_denials(denied.get(mod, {}).get('config'), mod) for mod in mods):
                denied[name] = {'config': {}}
        for name, entry in denied.items():
            base = inherited_denied.get(name, {}).get('config')
            if base:
                entry['config'] = _union_deny_lists(base, entry['config'])
        denied_modules = config.get('deniedModules') or {}
        for name, entry in denied.items():
            if name in _POLICY_MODULES:
                continue
            mods = list(dict.fromkeys([
                *denied_modules.get(name, ()),
                *inherited_modules.get(name, ()),
                *_inferred_modules(entry['config']),
            ]))
            for mod in mods:
                for source_map in (inherited_denied, denied):
                    mod_base = _module_denials(source_map.get(mod, {}).get('config'), mod)
                    if mod_base:
                        entry['config'] = _union_deny_lists(mod_base, entry['config'])
        path = settings_paths(target['workspace'], session_id=identity, global_only=is_managed(target))['session']
        update_settings(path, lambda current: overlay(current, {'overrides': denied}))
    if 'controls' in config:
        write_private(directory / 'control-state.json', json.dumps(config['controls']))
    if config.get('selection'): target['selection'] = copy.deepcopy(config['selection'])
