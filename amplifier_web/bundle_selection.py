"""Root selection policy and reversible worker-side bundle replacement."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import uuid
from pathlib import Path

from .host.config import app_home, write_private

_WINDOWS = os.name == 'nt'

# Bootstrap labels for known profiles before their manifests have been cached.
# A bundle's own display metadata always takes precedence.
BUNDLE_LABELS = {
    'foundation': ('Foundation', 'Standard Amplifier tools and agent orchestration.'),
    'amplifier-dev': ('Amplifier development', 'Tools and expertise for developing the Amplifier ecosystem.'),
    'exp-delegation': ('Experimental · Delegation only', 'Delegate work to specialized agents.'),
    'anchors': ('Anchors', 'General-purpose tools, instructions, and agents.'),
    'anchors-amp-dev': ('Anchors · Amplifier development', 'Anchors with Amplifier ecosystem knowledge and tooling.'),
    'work': ('Work', 'A small tool set with live delegation and managed context.'),
    'work-amp-dev': ('Work · Amplifier development', 'Work with Amplifier ecosystem knowledge and tooling.'),
    'anchors-work': ('Anchors + Work', 'Anchors capabilities with Work execution and context handling.'),
}


def catalog_entry(name, metadata=None):
    label, description = BUNDLE_LABELS.get(name, (name, 'Registered root bundle.'))
    metadata = metadata or {}
    display_name = metadata.get('display_name')
    if isinstance(display_name, str) and display_name.strip():
        label = display_name.strip()
    if isinstance(metadata.get('description'), str) and metadata['description'].strip():
        description = metadata['description'].strip()
    return {'name': name, 'value': name, 'label': label, 'description': description}


def defaults(home, workspace, app_bundle=None, *, global_only=False):
    from .bundle_defaults import fallback
    from .shared_settings import read_yaml, settings_paths
    paths = settings_paths(workspace, global_only=global_only)
    settings = {key: read_yaml(path) for key, path in paths.items()}
    values = {key: (value.get('bundle') or {}).get('active') if isinstance(value.get('bundle'), dict) else None
              for key, value in settings.items()}
    workspace_bundle = values.get('local') or values.get('project')
    release_intent = {}
    for value in settings.values():
        bundle = value.get('bundle')
        if isinstance(bundle, dict) and 'releaseDefault' in bundle:
            release_intent = {'bundle': {'releaseDefault': bundle['releaseDefault']}}
    effective = workspace_bundle or app_bundle or values['global'] or fallback(release_intent)
    source = 'workspace' if workspace_bundle else 'app' if app_bundle else 'shared'
    return {'app': app_bundle or None, 'workspace': workspace_bundle or None,
            'shared': values['global'] or None, 'effective': effective, 'source': source,
            'workspacePath': str(Path(workspace).expanduser().resolve()),
            'workspaceInherited': values.get('project') or None}


def reset_controls(value, *, reset_model=False):
    """Keep the user's goal and model pin, not old bundle module toggles/budgets."""
    result = {key: copy.deepcopy(value[key]) for key in ('goal', 'selection')
              if key in value and not (key == 'selection' and reset_model)}
    if 'selectionRevision' in value and value['selectionRevision'] is None:
        result['selectionRevision'] = None  # A reset cannot promote an inherited pin.
    return result


async def preview(controls, workspace, bundle):
    checked, _ = await inspect_bundle(controls, workspace, bundle)
    return checked


async def inspect_replacement(home, workspace, identity, bundle, *, selection=None, execution_workspace=None, replace_saved_selection=False):
    """Resolve the proposed root without ever loading the unavailable old root."""
    from .host.config import load_config
    from .host.session import ResolvedRoot, live_plan, load_root_bundle
    from .runtime_controls import public_config, validate_plan
    config = load_config(workspace, home=home, session_id=identity)
    execution_workspace = Path(execution_workspace or workspace).expanduser().resolve()
    root = await load_root_bundle(config, bundle, execution_workspace=execution_workspace)
    plan, _ = live_plan(root[1].to_mount_plan())
    validate_plan(plan)
    state = Path(home)/'sessions'/identity/'control-state.json'
    if state.exists() and not replace_saved_selection:
        saved = json.loads(state.read_bytes())
        selection = saved.get('selection', selection)
    providers = {row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-')
                 for row in plan.get('providers', []) if row.get('enabled', True)}
    compatible = not selection or (selection.get('instance') or selection.get('provider')) in providers
    checked = {'bundle': bundle, 'resolved': root[2],
        'fingerprint': hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest(),
        'modelCompatible': compatible, 'selection': public_config(selection),
        'changes': {}, 'instructionsChange': True, 'recovery': True,
        'overridesReset': state.with_name('configuration.json').exists(),
        'appCapabilities': list(config.app_bundles)}
    return checked, ResolvedRoot(config, bundle, root, execution_workspace=execution_workspace)


async def begin_replacement(home, workspace, config, *, admit=None):
    """Called only after acquiring Foundation's writer lock for this session."""
    request = config['bundleReplacement']
    checked, resolved = await inspect_replacement(home, workspace, config['id'], request['bundle'],
        selection=request.get('selection') if request.get('replaceSavedSelection') else config.get('selection'),
        execution_workspace=config.get('workingDirectory'),
        replace_saved_selection=request.get('replaceSavedSelection', False))
    if any(checked.get(key) != request.get(key) for key in ('bundle', 'fingerprint', 'selection')):
        raise ValueError('The replacement configuration changed. Preview the selected bundle again.')
    if not checked['modelCompatible'] and not request.get('resetModel'):
        raise ValueError('The pinned model is unavailable. Choose the new bundle model explicitly.')
    if request.get('deferred'):
        if admit is None:
            raise ValueError('The deferred bundle application has no host authority.')
        await admit()
    journal = BundleTransaction(home, workspace, config['id'])
    journal.begin()
    try:
        journal.select(request['bundle'], reset_model=request.get('resetModel', False))
    except BaseException:
        journal.restore()
        raise
    return journal, resolved


async def inspect_bundle(controls, workspace, bundle):
    from .host.config import load_config
    from .host.session import ResolvedRoot, live_plan, load_root_bundle
    from .runtime_controls import identity, public_config, validate_plan
    config = load_config(workspace, session_id=controls.session.session_id)
    execution_workspace = Path(controls.session.coordinator.get_capability('session.working_dir') or config.workspace).expanduser().resolve()
    root = await load_root_bundle(config, bundle, execution_workspace=execution_workspace)
    _, loaded, resolved = root
    plan, _ = live_plan(loaded.to_mount_plan())
    validate_plan(plan)
    current = controls.configuration()['plan']
    def names(value, section):
        if section == 'agents': return set(value.get(section, {}))
        if section == 'providers':
            return {row.get('instance_id') or row.get('id') or row['module'].removeprefix('provider-')
                    for row in value.get(section, []) if row.get('enabled', True)}
        return {identity(row) for row in value.get(section, []) if row.get('enabled', True)}
    changes = {}
    for section in ('tools', 'agents', 'hooks', 'providers'):
        before, after = names(current, section), names(plan, section)
        changes[section] = {'added': sorted(after-before), 'removed': sorted(before-after)}
    for section in ('orchestrator', 'context'):
        changes[section] = {'before': current.get('session', {}).get(section, {}).get('module'),
                            'after': plan.get('session', {}).get(section, {}).get('module')}
    # An unavailable pin must be an explicit choice, never a silent model change.
    saved = json.loads(controls.state_path().read_bytes()) if controls.state_path().exists() else {}
    selection = controls.selection or saved.get('selection')
    compatible = not selection or (selection.get('instance') or selection.get('provider')) in names(plan, 'providers')
    stamp = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()
    return {'bundle': bundle, 'resolved': resolved, 'fingerprint': stamp,
            'changes': changes, 'modelCompatible': compatible,
            'selection': public_config(selection), 'instructionsChange': True,
            'overridesReset': controls.state_path().with_name('configuration.json').exists(),
            'appCapabilities': list(config.app_bundles)}, ResolvedRoot(config, bundle, root, execution_workspace=execution_workspace)


def _private_folder(path):
    """Create the app-owned journal folder with the private writer's policy."""
    if _WINDOWS:
        from .windows_files import directory
        with directory(path, owned_root=app_home(), create=True):
            pass
    else:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)


class BundleTransaction:
    """Journal session files as bytes; crash recovery restores the source.

    Saved history is UTF-8, regardless of the Windows process's text encoding.
    """
    def __init__(self, home, workspace, identity):
        from .host.storage import SessionStore
        self.local = Path(home) / 'sessions' / identity
        self.native = SessionStore.for_app(home, workspace).directory(identity)
        self.path = self.local / 'bundle-transition.json'
        self.paths = {f'{kind}/{name}': directory/name for kind, directory, names in (
            ('local', self.local, ('configuration.json', 'control-state.json', 'effective-configuration.json',
                                   'inherited-selection.json')),
            ('native', self.native, ('transcript.jsonl', 'transcript.jsonl.backup', 'metadata.json', 'metadata.json.backup')))
            for name in names}

    def _write(self, key, path, content):
        if key.startswith('native/'):
            # Shared history is outside app_home(). Use its own writer, not
            # the app-private writer with its ownership boundary and 1 MiB cap.
            from .host.storage import SessionStore
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            SessionStore._atomic(path, content)
        else:
            write_private(path, content)

    def begin(self):
        if self.path.exists(): raise ValueError('An earlier bundle change needs recovery before another change.')
        files = {key: base64.b64encode(path.read_bytes()).decode('ascii') if path.exists() else None
                 for key, path in self.paths.items()}
        # A long chat's recovery journal exceeds the private writer's 1 MiB cap.
        from .host.storage import SessionStore
        _private_folder(self.local)
        SessionStore._atomic(self.path, json.dumps({'version': 2, 'files': files}).encode('ascii'))

    def restore(self):
        if not self.path.exists(): return False
        saved = json.loads(self.path.read_bytes())
        version, files = saved.get('version'), saved.get('files')
        # Journals written before inherited pins were journaled omit that file.
        optional = {'local/inherited-selection.json'}
        if (version not in (1, 2) or not isinstance(files, dict)
                or not set(self.paths) - optional <= set(files) <= set(self.paths)):
            raise ValueError('The saved bundle transition cannot be recovered automatically.')
        for key, path in self.paths.items():
            if key not in files:
                continue
            value = files[key]
            if version == 1 and _WINDOWS and key.startswith('native/') and not path.is_relative_to(app_home()):
                # V1 read text using the platform encoding, changing line ends
                # and sometimes characters. Its Windows private writer refused
                # external shared history before changing it. Keep those original
                # files, rather than replacing them with the journal's text.
                continue
            if value is None: path.unlink(missing_ok=True)
            else: self._write(key, path, base64.b64decode(value) if version == 2 else value.encode('utf-8'))
        self.path.unlink()
        return True

    def commit(self):
        self.path.unlink()

    def select(self, bundle, *, reset_model=False):
        metadata = self.native/'metadata.json'
        value = json.loads(metadata.read_bytes()) if metadata.exists() else {}
        value.update(bundle_name=bundle, bundle=bundle, preserve_system=False)
        self._write('native/metadata.json', metadata, json.dumps(value).encode('ascii'))
        transcript = self.native/'transcript.jsonl'
        if transcript.exists():
            # Byte line splitting does not mistake U+2028 or U+0085 inside
            # a message for JSONL record boundaries. Keep original line ends too.
            rows = transcript.read_bytes().splitlines(keepends=True)
            # User/tool history remains byte-for-byte intact. New root instructions replace old
            # authoritative system rows; the journal retains originals until commit.
            self._write('native/transcript.jsonl', transcript, b''.join(
                row for row in rows if row.strip() and json.loads(row).get('role') not in {'system', 'developer'}))
        for name in ('configuration.json', 'effective-configuration.json'):
            (self.local/name).unlink(missing_ok=True)
        state = self.local/'control-state.json'
        if state.exists(): write_private(state, json.dumps(reset_controls(json.loads(state.read_bytes()), reset_model=reset_model)))


async def prepare_switch(worker, args):
    """Checkpoint the old worker; mount the replacement in a new process."""
    worker.controls.require_idle()
    checked, _ = await inspect_bundle(worker.controls, worker.workspace, args['bundle'])
    expected = getattr(worker, 'bundle_preview', None)
    if args.get('previewId') and (not expected or expected['previewId'] != args['previewId'] or any(
            checked[key] != expected[key] for key in ('bundle', 'fingerprint', 'selection'))):
        raise ValueError('The bundle selection changed. Preview it again before applying.')
    if not checked['modelCompatible'] and not args.get('resetModel'):
        worker.bundle_preview = {**checked, 'previewId': str(uuid.uuid4())}
        return {'requiresModelChoice': True, 'preview': worker.bundle_preview}
    # Resolution can await external reads. Recheck immediately before saving and
    # yielding this owner; no candidate modules are imported in this process.
    worker.controls.require_idle()
    await worker.controls.checkpoint()
    return {'replacement': {**checked, 'resetModel': args.get('resetModel', False)}}
