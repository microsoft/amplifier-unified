"""Fresh conversations can inherit reviewed configuration, never execution state."""
import copy
import json
from pathlib import Path
import re
import uuid

from .host.config import write_private
from .managed_chats import is_managed
from .runtime_controls import public_config
from .shared_settings import settings_paths, read_yaml, update_settings, overlay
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
    identity = source.get('runtimeSessionId') or source['id']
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
            and expected in {current.get('configurationHash'), current.get('legacyConfigurationHash')})


def configuration_changes(previous, current):
    before, after = previous.get('configurationParts'), current.get('configurationParts')
    if not before or not after: return []
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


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
    identity = session.get('runtimeSessionId') or session.get('nativeIdentity') or session['id']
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
    identity = source.get('runtimeSessionId') or source['id']
    directory = service.data_dir / 'sessions' / identity
    effective = directory / 'effective-configuration.json'
    override = directory / 'configuration.json'
    path = effective if effective.exists() else override
    if not path.exists():
        raise ValueError('Prepare the source configuration before previewing a new-task schedule')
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
    legacy = fingerprint(config)
    from .host.components import portable_module_sources
    config['plan'] = plan = portable_module_sources(plan, service.data_dir)
    config['controls'] = normalized_controls(controls, selection)
    categories = {key: config.get(key) for key in ('workspace', 'bundle', 'selection', 'sourceSettings', 'location')}
    from .runtime_controls import PLAN_KEYS
    categories.update({'plan.' + key: plan.get(key) for key in PLAN_KEYS})
    categories['plan.other'] = {key: value for key, value in plan.items() if key not in PLAN_KEYS}
    categories.update({'controls.' + key: value for key, value in config['controls'].items()})
    return config, {**location, **diagnostics, 'workspace': config['workspace'], 'bundle': config['bundle'],
                    'selection': public_config(selection), 'configurationHash': fingerprint(config),
                    'legacyConfigurationHash': legacy,
                    'configurationParts': {key: fingerprint(value) for key, value in categories.items()}}


def prepare(service, args, origin, caller_session_id, *, prepared_identity=None):
    from .collaboration import CREATION
    if creation := CREATION.get():
        receipt = service.collaboration.receipt(creation[4]['requestId'])
        if reason := service.collaboration.creation_guard(receipt):
            raise ValueError(reason)
    identity = args.get('id') or prepared_identity
    from .managed_deletion import removed
    if removed(service.db, identity, args.get('workspace')):
        raise ValueError('This conversation was permanently deleted. Start a new chat instead.')
    if identity:
        if str(uuid.UUID(identity)) != identity: raise ValueError('Use a canonical UUID for a new conversation')
        from .session_files import amplifier_home
        native_exists = any((amplifier_home() / 'projects').glob('*/sessions/' + identity))
        if native_exists or (service.data_dir / 'sessions' / identity).exists() or any(row['id'] == identity for row in service.state['sessions']) or (getattr(service, 'directory', None) is not None and service.directory.contains(identity)):
            raise ValueError('This conversation identity already exists; reuse the original creation command receipt')
    if any(row.get('_deleting') and not row.get('_deleting_preserve_workspace') and row.get('workspace') == args.get('workspace') for row in service.state['sessions']):
        raise ValueError('This chat folder is being deleted. Start a new chat instead.')
    inheritance = args.get('inheritConfiguration')
    if not inheritance: return None
    source_id = inheritance['sessionId']
    if origin not in {'ui', 'user', 'scheduler'} and source_id != caller_session_id:
        raise ValueError('Configuration inheritance belongs to the calling conversation')
    if inheritance.get('scheduledRunId'):
        if origin != 'scheduler': raise ValueError('Scheduled creation is reserved for the owning scheduler')
        from .scheduled_destinations import creation_guard
        creation_guard(service.schedules, source_id, inheritance['scheduledRunId'], identity)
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
    identity = target.get('runtimeSessionId') or target['id']
    directory = service.data_dir / 'sessions' / identity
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
    write_private(directory / 'control-state.json', json.dumps(config['controls']))
    if config['selection']: target['selection'] = copy.deepcopy(config['selection'])
