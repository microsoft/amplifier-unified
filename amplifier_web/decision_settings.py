"""Bind provider-owned decision models to optional consumers. No credential I/O."""
import copy
from importlib.metadata import entry_points

from .decision_account_catalog import backend_metadata, runtime_metadata


def row_id(row):
    return row.get('id') or row.get('instance_id') or row['module'].removeprefix('provider-')


def catalogs(*, unique=False):
    result, seen, ambiguous = {}, set(), set()
    for entry in entry_points(group='amplifier.decision_backends'):
        try:
            value = entry.load()()
            metadata = backend_metadata(value)
            if metadata is None:
                continue
            module, definition, validate = metadata
            if unique:
                if module in seen:
                    ambiguous.add(module)
                seen.add(module)
            # Preserve the settings catalog's first valid declaration. Runtime
            # discovery separately refuses ambiguous mounts of the same module.
            if module in result:
                continue
            if definition.get('configuration_key') == 'decisions':
                row = copy.deepcopy(definition)
                runtime = value.get('runtime') or {}
                # Settings only consumes this optional conditional hint. Other
                # runtime shapes have never hidden an otherwise usable account.
                if set(runtime) == {'kind', 'module', 'when'}:
                    hook, conditional = runtime_metadata(value)
                    if hook and conditional:
                        row['decision_only_when'] = {'chat_enabled': False}
                result[module] = (row, validate)
        except Exception:
            continue  # A broken optional provider cannot break ordinary setup.
    return {module: row for module, row in result.items() if not unique or module not in ambiguous}


def _backends(row):
    config = row.get('config', {}).get('decisions') or {}
    if not isinstance(config, dict):
        return {}
    if isinstance(config.get('backends'), dict):
        return config['backends']
    return {config['id']: config} if config.get('id') else {}


def describe(settings, providers=None):
    definitions = catalogs()
    from .decision_namespace import logical_rows
    from .host.config import disabled_providers
    providers = logical_rows(settings)
    disabled = disabled_providers(settings)
    available, backends = [], {}
    for row in providers:
        identity = row_id(row)
        definition = definitions.get(row.get('module'))
        if not definition or row.get('enabled') is False or identity in disabled:
            continue
        public = copy.deepcopy(definition[0])
        public.update(id=identity, module=row['module'], label=f"{public['label']} · {identity}")
        configured = {item.get('model') for item in _backends(row).values() if isinstance(item, dict) and item.get('model')}
        if not public.get('default_model') and len(configured) == 1:
            public['default_model'] = next(iter(configured))
        available.append(public)
        for name, backend in _backends(row).items():
            if isinstance(backend, dict):
                backends[name] = {key: backend[key] for key in ('model', 'endpoint', 'enabled') if key in backend}
                backends[name]['provider'] = identity
    value = settings.get('decision_models') or {}
    selection = {purpose: {key: row[key] for key in ('mode', 'backend', 'allow_external_state') if key in row}
                 for purpose, row in value.get('selection', {}).items() if isinstance(row, dict)}
    services = [{'module': module, 'name': row['label'], 'decisionOnly': True,
                 **({'decisionOnlyWhen': copy.deepcopy(row['decision_only_when'])}
                    if row.get('decision_only_when') else {}),
                 **copy.deepcopy(row.get('connection', {}))}
                for module, (row, _) in definitions.items()
                if row.get('decision_only') is True or row.get('decision_only_when')]
    return {'catalog': available, 'services': services, 'backends': backends, 'selection': selection,
            'takesEffect': 'new_sessions', 'activation': 'consumer_owned'}
