"""Sandbox provider for the existing task resource and operation owners.

POSIX calls use the isolated worker; native desktops use the trusted included
library on the settled task thread. Passive reads never install or create guests.
"""
from __future__ import annotations

import os
import json
import logging
from importlib import metadata
from pathlib import Path
import re
import stat
import sys
import subprocess
import sqlite3
from contextlib import closing

from filelock import FileLock, Timeout as LockTimeout

logger = logging.getLogger(__name__)

REPOSITORY = 'https://github.com/bkrabach/amplifier-smart-tool-sandbox'
FIELDS = {'stateRoot', 'baselineId', 'baselineRevision', 'name', 'location', 'retention', 'network', 'profile'}


def engine_prefix(home=None):
    """Use only the serving install's verified immutable engine component."""
    from .consumer_updates import running_runtime
    runtime = running_runtime(home)
    if runtime is None:
        return None  # Source installations can use an existing complete tool set.
    included = runtime.manifest['build_inputs'].get('sandbox_engines')
    if included is None:
        return None  # Earlier immutable runtimes do not contain engines.
    if (runtime.manifest.get('target', '').startswith('windows-')
            and isinstance(included, dict) and included.get('path') is None):
        return None  # Windows uses the operating system's Sandbox capability.
    if not isinstance(included, dict) or included.get('path') != 'runtime/sandbox':
        raise ValueError('The included Sandbox engine binding is invalid. Repair Amplifier.')
    prefix = runtime.folder / 'runtime/sandbox'
    if prefix.is_symlink() or not prefix.is_dir():
        raise ValueError('The included Sandbox engine is missing. Repair Amplifier.')
    return str(prefix)


def engine_environment(home=None, *, row=None):
    # A started guest keeps its original engine even after the app updates.
    # The SDK validates that saved engine; this is not a new selection owner.
    prefix = (row['sandboxEnginePrefix'] if row and 'sandboxEnginePrefix' in row
              else engine_prefix(home))
    return {'SANDBOX_COMPUTER_ENGINE_PREFIX': prefix} if prefix else {}


def retained_engine_references(home):
    """Read existing resource/setup records without initializing the Sandbox SDK.

    The candidate prefix is saved before acquisition and retained on unknown
    outcomes. A successful SDK result replaces it with its actual dependency.
    Normal Stop keeps it; only confirmed removal releases it. An interrupted
    source import also keeps its original tools until setup has settled.
    """
    from .runtime_environment_retention import stat_witness, references_unchanged
    folder = Path(home) / 'workspace-resources'
    path = folder / 'reservations.sqlite3'
    snapshot = {'witnesses': [(str(p), stat_witness(p)) for p in (
        folder, path, path.with_name(path.name + '-wal'), path.with_name(path.name + '-journal'))]}
    prefixes = set()
    def retain(prefix):
        if prefix is None:
            return
        if (not isinstance(prefix, str) or not Path(prefix).is_absolute()
                or '..' in Path(prefix).parts or '\x00' in prefix):
            raise ValueError('A retained Sandbox engine dependency is invalid.')
        prefixes.add(prefix)
    if path.exists():
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError('The resource ledger is unavailable; included engines are retained.')
        with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
            # Stream existing bodies one at a time. The maintenance subprocess
            # bounds total work; old chats do not create a new cleanup threshold.
            rows = db.execute("SELECT CASE WHEN length(body) <= 1048576 THEN body END "
                              "FROM allocations WHERE status != 'retired'")
            for (raw,) in rows:
                if raw is None:
                    raise ValueError('A retained resource record exceeds its read bound.')
                row = json.loads(raw)
                if not isinstance(row, dict):
                    raise ValueError('A retained resource record is invalid.')
                if row.get('backendType') != 'sandbox':
                    continue
                retain(row.get('sandboxEnginePrefix'))
    from . import test_environment_setup as setup
    folder = Path(home) / 'test-runner-setup'
    snapshot['witnesses'].append((str(folder), stat_witness(folder)))
    if folder.exists():
        with os.scandir(folder) as entries:
            for entry in entries:
                if not re.fullmatch(r'[a-f0-9]{32}\.json', entry.name):
                    continue
                path = Path(entry.path)
                snapshot['witnesses'].append((str(path), stat_witness(path)))
                row = setup.read_json(path)
                if not isinstance(row, dict) or not isinstance(row.get('intent'), dict):
                    raise ValueError('A retained Sandbox setup record is invalid.')
                if row['intent'].get('action') != 'testing.sandbox.setup':
                    continue
                if (row.get('id') != path.stem or 'sandboxEnginePrefix' not in row
                        or row.get('state') not in setup.ACTIVE | {'outcome_unknown', 'completed', 'failed'}):
                    raise ValueError('A retained Sandbox setup dependency is invalid.')
                if row['state'] in setup.ACTIVE | {'outcome_unknown'}:
                    retain(row['sandboxEnginePrefix'])
    if not references_unchanged(snapshot):
        raise ValueError('Sandbox engine references changed during inspection.')
    return {**snapshot, 'prefixes': sorted(prefixes)}


def package_contract(value):
    from .sandbox_environment_worker import included_contract
    if value != included_contract():
        raise ValueError('The included Sandbox library contract is not supported.')
    return dict(value)


def installed_package():
    """Local package metadata only; no library import, engine probe or setup."""
    from .sandbox_environment_worker import PACKAGE_NAME, included_version
    try:
        version = metadata.version(PACKAGE_NAME)
    except metadata.PackageNotFoundError:
        version = None
    compatible = included_version(version)
    return {'id': 'sandbox', 'label': 'Sandbox', 'ownership': 'included',
            'package': PACKAGE_NAME, 'version': version, 'installed': version is not None,
            'compatible': compatible,
            'status': 'installed' if compatible else 'incompatible' if version is not None else 'missing'}


def check_setup(state_root=None, *, action='setup-check', source_operation=None, engine_reference=None,
                state_identity=None, capture_identity=False, preset=None):
    """Only the explicit setup owner calls this included-library worker."""
    from .sandbox_environment_worker import ALLOWED_PRESETS, included_contract
    _included(included_contract())
    if action not in {'setup-check', 'setup-prepare', 'setup-recover'}:
        raise ValueError('Choose the existing Sandbox setup operation.')
    if preset is not None and (not isinstance(preset, str) or preset not in ALLOWED_PRESETS):
        raise ValueError('Choose a supported Ubuntu setup preset.')
    payload = {'action': action, 'stateRoot': state_root, 'sandboxPackage': included_contract()}
    if source_operation is not None:
        payload['sourceOperationId'] = source_operation
    if state_identity is not None:
        payload['stateIdentity'] = state_identity
    if capture_identity:
        payload['captureIdentity'] = True
    if preset is not None:
        payload['preset'] = preset
    if os.name == 'nt':
        return native_call({**payload, 'action': 'setup-check'})
    environment = {'PATH': os.environ.get('PATH', os.defpath), 'HOME': str(Path.home()), 'LANG': 'C.UTF-8'}
    environment.update(engine_environment(row=engine_reference))
    if 'XDG_STATE_HOME' in os.environ:
        environment['XDG_STATE_HOME'] = os.environ['XDG_STATE_HOME']
    process = subprocess.Popen([sys.executable, '-I', '-B', str(Path(__file__).with_name('sandbox_environment_worker.py'))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=environment)
    # Library probes own their finite time limits. Do not detach a registry
    # initialization/upgrade while releasing the existing setup lock.
    output, _ = process.communicate(json.dumps(payload).encode())
    if process.returncode or len(output) > 48 * 1024:
        raise RuntimeError('Sandbox did not confirm its setup result. Its existing records were kept.')
    result = json.loads(output)
    if not isinstance(result, dict) or result.get('ok') is not True:
        code = result.get('code') if isinstance(result, dict) else None
        message = result.get('message') if isinstance(result, dict) else None
        if (isinstance(code, str) and re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,63}', code)
                and code != 'sandbox_result_unconfirmed'
                and isinstance(message, str) and message.strip()):
            clean_message = ' '.join(re.sub(r'[\x00-\x1f\x7f]+', ' ', message).split())[:600]
            if clean_message:
                raise RuntimeError(f'Sandbox setup failed ({code}): {clean_message}')
        raise RuntimeError('Sandbox did not confirm its setup result. Continue the original setup to inspect it; nothing was replayed.')
    return result


def _included(value):
    contract = package_contract(value)
    package = installed_package()
    if not package['installed']:
        raise ValueError('The included Sandbox package is missing. Repair Amplifier before using it.')
    if not package['compatible']:
        raise ValueError('The included Sandbox package does not support this library contract. Repair Amplifier before using it.')
    return contract


def interpreter(config):
    """Use current compatible software for an included library's saved instance."""
    if 'sandboxPackage' not in config:
        return config['python']
    if any(key in config for key in ('python', 'installationId', 'commit')):
        raise ValueError('Included Sandbox software cannot select a managed interpreter.')
    _included(config['sandboxPackage'])
    return sys.executable


def settings(value):
    from .sandbox_native_desktop import selected
    native = selected(value)
    if native:
        expected = (FIELDS - {'baselineId', 'baselineRevision'}) | {'kind', 'memoryMb'}
        if (set(value) != expected or value['retention'] != 'destroy' or value['network'] != 'none'
                or value['profile'] != 'installer' or type(value['memoryMb']) is not int
                or not 2048 <= value['memoryMb'] <= 65536):
            raise ValueError('Choose a disposable Windows desktop with no network or shared folders.')
        fields = ('name', 'location')
    else:
        fields = ('baselineId', 'name', 'location')
    if not isinstance(value, dict) or not native and set(value) != FIELDS:
        raise ValueError('Choose the complete prepared Sandbox location and baseline.')
    for key in fields:
        if (not isinstance(value[key], str) or not 1 <= len(value[key]) <= 120
                or any(ord(c) < 32 for c in value[key])):
            raise ValueError('The Sandbox needs a clear environment and computer name.')
    if not native and (type(value['baselineRevision']) is not int or value['baselineRevision'] < 1):
        raise ValueError('Choose an exact prepared Sandbox baseline revision.')
    if (value['retention'] not in {'destroy', 'retain-on-failure', 'persistent'}
            or value['network'] not in {'none', 'internet-only'}
            or value['profile'] not in {'installer', 'automation'}):
        raise ValueError('Choose a supported Sandbox retention, network and workload policy.')
    root = value['stateRoot']
    if not isinstance(root, str) or '\x00' in root or not Path(root).is_absolute() or '..' in Path(root).parts:
        raise ValueError('Sandbox requires its existing private absolute state directory.')
    return dict(value)


def validate_configuration(app, value):
    from .sandbox_native_desktop import selected as desktop
    native = desktop(value.get('sandbox'))
    if (native and os.name != 'nt') or (not native and os.name != 'posix'):
        raise ValueError('Choose the Sandbox environment supported by this computer.')
    base = {'enabled', 'backend', 'sandbox'}
    managed = 'installationId' in value or 'commit' in value
    expected = base | {'installationId', 'commit'} if managed else base | ({'sandboxPackage'} if 'sandboxPackage' in value else set())
    if set(value) != expected:
        raise ValueError('Sandbox settings must remain separate from Docker and Incus settings.')
    selected = settings(value['sandbox'])
    if native and managed:
        raise ValueError('Windows desktops use the Sandbox software included with Amplifier.')
    if managed:
        identity, commit = value['installationId'], value['commit']
        if (not isinstance(identity, str) or not re.fullmatch('[a-f0-9]{24}', identity)
                or not isinstance(commit, str) or not re.fullmatch('[a-f0-9]{40}', commit)):
            raise ValueError('Select an exact installed Sandbox source.')
        rows = getattr(getattr(app, 'smart_tools', None), 'state', {}).get('installations', ())
        installed = next((item for item in rows if item.get('id') == identity), None)
        if (not installed or installed.get('status') != 'installed' or installed.get('commit') != commit
                or installed.get('repository', '').removesuffix('.git') != REPOSITORY):
            raise ValueError('Install the selected Sandbox package before enabling its provider.')
        root = app.data_dir / 'smart-tools' / 'installs' / identity
        python = root / 'venv' / 'bin' / 'python'
        if installed.get('python') != str(python) or not python.is_file() or root.is_symlink() or (root / 'venv').is_symlink():
            raise ValueError('The exact installed Sandbox interpreter is unavailable.')
        qualified = {**value, 'python': str(python)}
    else:
        from .sandbox_environment_worker import included_contract
        qualified = {**value, 'sandboxPackage': _included(value.get('sandboxPackage', included_contract()))}
    state = Path(selected['stateRoot'])
    if native:
        from .test_origin_files import directory
        with directory(state, private=True):
            pass
        return {**qualified, 'sandbox': selected}, 'configured', (
            'Windows desktop on this computer. Closing it discards its contents; desktop readiness has not been checked.')
    if any(p.is_symlink() for p in (state, *state.parents)):
        raise ValueError('The prepared Sandbox state directory was replaced.')
    info = state.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Sandbox requires an existing private state directory owned by this account.')
    return {**qualified, 'sandbox': selected}, 'configured', (
        f"Sandbox · {selected['name']} · on {selected['location']}. "
        'The installed provider is configured; guest and desktop readiness have not been checked.')


def public(home, row):
    from .task_resources import directory
    return {key: value for key, value in {
        'id': row['id'], 'sessionId': row['sessionId'], 'workspaceId': row['workspaceId'],
        'revision': row['revision'], 'profileId': 'sandbox', 'provider': 'sandbox',
        'name': row['sandboxName'], 'location': row['sandboxLocation'],
        'status': row.get('environmentState', 'unknown'), 'sandbox': row.get('sandboxBinding'),
        'readiness': row.get('sandboxReadiness'), 'sourceCopied': False,
        **({'kind': 'windows-desktop', 'operations': ['open', 'reconcile', 'remove'],
            'lifetime': 'disposable'} if row.get('sandboxKind') == 'windows-desktop' else {}),
        'lastOperation': row.get('lastOperation'), 'lastInspection': row.get('lastInspection'),
        'observation': row.get('observation'), 'reason': row.get('reason'),
        'retention': {'path': str(directory(home, row)), 'policy': row['sandboxRetention'],
                      'receiptsPreserved': True, 'guestFilesExported': False},
    }.items() if value is not None}


def native_call(payload):
    """Called on the existing settled task thread, never the host event loop.

    The trusted included library already bounds native calls and strips their
    environment. Calling it directly preserves its interactive account context
    and avoids another subprocess/Job owner around the desktop's lifecycle.
    """
    from contextlib import ExitStack
    from .sandbox_environment_worker import execute_call, refusal
    try:
        _included(payload['sandboxPackage'])
    except ValueError:
        return refusal('sandbox_package_unavailable', 'Repair Amplifier to restore the included Sandbox software.')
    from sandbox_computer import lib
    with ExitStack() as held:
        if payload['action'] != 'setup-check':
            from .test_origin_files import directory
            try:
                held.enter_context(directory(Path(payload['sandbox']['stateRoot']), private=True))
            except (OSError, ValueError):
                return refusal('sandbox_private_location_changed', 'The original Sandbox folder is unavailable or changed. No desktop action started.')
        try:
            return execute_call(payload, lib)
        except Exception:
            return {'ok': False, 'status': 'unknown', 'code': 'sandbox_result_unconfirmed',
                    'message': 'Windows Sandbox did not confirm this operation. Inspect its original desktop; nothing was replayed.'}


def project(home, row, request):
    from . import task_environments as owner
    result = request['result']
    changes = {'pendingRequest': None}
    if request['action'] == 'workspace.environments.reconcile':
        # Inspection never terminalizes a different unknown command.
        changes['lastInspection'] = request
    else:
        changes['lastOperation'] = request
    if result.get('sandbox'):
        changes['sandboxBinding'] = result['sandbox']
        prefix = result['sandbox'].get('enginePrefix')
        if prefix is not None or result.get('ok') and 'enginePrefix' in result['sandbox']:
            changes['sandboxEnginePrefix'] = prefix
    if result.get('readiness'):
        changes['sandboxReadiness'] = result['readiness']
    if request['state'] == 'outcome_unknown' and request['action'] == 'workspace.environments.execute':
        changes['uncertainCommand'] = request['requestId']
    if request['action'] == 'workspace.environments.start' and result.get('effectAdmitted') is False:
        changes.update(environmentState='not-started', backendAdmitted=False)
    if result.get('ok') or result.get('commandCompleted'):
        changes.update(environmentState=result['status'], reason=None)
        if request['action'] in {'workspace.environments.stop', 'workspace.environments.remove'}:
            changes['uncertainCommand'] = None
        if result['status'] == 'removed':
            changes['status'] = 'retired'
    elif result.get('effectAdmitted') is not False:
        changes.update(environmentState='unknown', reason=result.get('message'))
    return owner.save(home, row, **changes)


def _guest_reach_device_id(env_id: str) -> str:
    return f'sandbox-vm-{env_id}'


def _guest_reach_summary(attachment) -> dict[str, object]:
    bridge = attachment.bridge
    return {
        'attached': True,
        'deviceId': bridge.device_id,
        'browserReady': bridge.browser_ready is True,
        'vmIsolated': bridge.vm_isolated is True,
    }


def _detach_environment_guest_reach(app, env_id) -> bool:
    if app is None or not env_id:
        return False
    computers = getattr(app, 'computers', None)
    detach_fn = getattr(computers, 'detach_environment_guest_reach', None)
    if not callable(detach_fn):
        return False
    try:
        return bool(detach_fn(str(env_id)))
    except Exception as exc:
        logger.warning('Failed to detach Sandbox guest Reach for %s: %s', env_id, exc)
        return False


_WORKER_FALLBACK_TMP = Path('/tmp')


def _build_guest_reach_engine(state_root: Path, instance_id: str):
    from sandbox_computer.engines.qemu import QemuEngine

    engine = QemuEngine(state_root)
    if (
        os.name == 'posix'
        and not engine.socket(instance_id, 'reach-vm').exists()
        and engine.sockets.parent != _WORKER_FALLBACK_TMP
    ):
        fallback = _WORKER_FALLBACK_TMP / engine.sockets.name
        try:
            info = fallback.lstat()
            if (
                not stat.S_ISLNK(info.st_mode)
                and stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and not (info.st_mode & 0o077)
                and (fallback / engine.socket(instance_id, 'reach-vm').name).exists()
            ):
                engine.sockets = fallback
        except OSError:
            pass
    return engine


def _attach_guest_reach(app, row, config, binding, *, env_id: str, device_id: str):
    from .sandbox_guest_reach import attach_sandbox_guest_reach

    state_root = Path(config['sandbox']['stateRoot'])
    instance_id = str(binding['id'])
    engine = _build_guest_reach_engine(state_root, instance_id)
    return attach_sandbox_guest_reach(
        app.computers,
        engine=engine,
        instance_id=instance_id,
        owner=str(binding.get('owner') or row.get('sandboxOwner') or ''),
        state_root=state_root,
        generation=binding.get('generation'),
        disposable=(binding.get('retention') == 'destroy'),
        network_policy=str(binding.get('network') or 'none'),
        accelerator=binding.get('accelerator'),
        session_id=row.get('sessionId'),
        name=str(row.get('sandboxName') or "Amplifier's own computer"),
        device_id=device_id,
    )


def _existing_guest_reach_matches(existing, instance_id: str, generation) -> bool:
    bridge = getattr(existing, 'bridge', None)
    socket_ready_fn = getattr(bridge, 'socket_ready', None)
    return (
        bridge is not None
        and getattr(bridge, 'instance_id', None) == instance_id
        and getattr(bridge, 'generation', None) == generation
        and callable(socket_ready_fn)
        and socket_ready_fn() is True
    )


def _try_attach_guest_reach(app, row, config, binding, *, env_id: str, instance_id: str) -> dict[str, object] | None:
    attachment = None
    try:
        attachment = _attach_guest_reach(
            app,
            row,
            config,
            binding,
            env_id=env_id,
            device_id=_guest_reach_device_id(env_id),
        )
        attach_fn = getattr(app.computers, 'attach_environment_guest_reach', None)
        if callable(attach_fn):
            attach_fn(env_id, attachment)
        return _guest_reach_summary(attachment)
    except Exception as exc:
        logger.warning(
            'Sandbox guest Reach auto-attach failed for environment %s (instance %s): %s',
            env_id,
            instance_id,
            exc,
        )
        if attachment is not None:
            try:
                attachment.detach()
            except Exception:
                pass
        _detach_environment_guest_reach(app, env_id)
        return None


def _sync_guest_reach(app, row, config, *, action: str) -> dict[str, object] | None:
    computers = getattr(app, 'computers', None) if app is not None else None
    env_id = str(row.get('id') or '')
    if computers is None or not env_id:
        return None
    state = str(row.get('environmentState') or '')
    if row.get('sandboxKind') == 'windows-desktop' or action == 'stop' or state != 'running':
        _detach_environment_guest_reach(app, env_id)
        return None
    binding = row.get('sandboxBinding') if isinstance(row.get('sandboxBinding'), dict) else {}
    instance_id = str(binding.get('id') or '')
    if binding.get('reachChannel') is not True or not instance_id:
        if action == 'reconcile':
            _detach_environment_guest_reach(app, env_id)
        return None
    if action not in ('start', 'reconcile'):
        return None
    existing_fn = getattr(computers, 'environment_guest_attachment', None)
    existing = existing_fn(env_id) if callable(existing_fn) else None
    if existing is not None:
        if _existing_guest_reach_matches(existing, instance_id, binding.get('generation')):
            return _guest_reach_summary(existing)
        _detach_environment_guest_reach(app, env_id)
    return _try_attach_guest_reach(app, row, config, binding, env_id=env_id, instance_id=instance_id)


def effect(app, row, action, args, config, request, admit):
    from . import task_environments as owner
    from . import task_resources as storage
    home, sid = app.data_dir, row['sessionId']
    dispatched = locked = False
    lock = FileLock(str(home / 'workspace-resources' / ('environment-' + row['id'] + '.lock')), timeout=0)
    try:
        lock.acquire()
        locked = True
        admit()
        row = owner.get(home, sid, row['id'])
        if action != 'start' and row['revision'] != args['expectedRevision']:
            raise ValueError('The environment changed. Inspect its current revision.')
        if row.get('backendType') != 'sandbox' or row['backendKey'] != owner.config_key(config):
            raise ValueError('The original Sandbox provider changed.')
        if row.get('pendingRequest'):
            prior = app.operations.requests.read(sid, row['pendingRequest'])
            if owner.confirmed_result(row, prior):
                row = project(home, row, prior)
            elif action != 'reconcile':
                raise ValueError('The earlier Sandbox operation is unsettled. Inspect its original result.')
            else:
                # The same per-resource lock is now held; the old host executor
                # ended without a receipt. Observation never repeats its effect.
                if prior.get('state') == 'admitting':
                    prior = app.operations.requests.finish(prior, 'outcome_unknown',
                        message='The operation ended without a confirmed result; nothing was replayed.')
                row = owner.save(home, row, pendingRequest=None, lastOperation=prior,
                    **({'uncertainCommand': prior['requestId']}
                       if prior.get('action') == 'workspace.environments.execute' else {}))
        if row.get('uncertainCommand') and action == 'execute':
            raise ValueError('The earlier Sandbox command is unknown. Inspection cannot prove it ended; normal stop remains available.')
        if action == 'start':
            row = storage.allocate(home, row, admit)
        elif storage.observe(home, row)['observation'] != 'present':
            raise ValueError('The retained Sandbox owner directory changed.')
        if row['status'] == 'retired' and action != 'reconcile':
            raise ValueError('This Sandbox has already been released.')
        admit()
        if action == 'stop':
            _sync_guest_reach(app, row, config, action=action)
        if (action == 'remove' and not row.get('backendAdmitted')
                and row.get('lastOperation', {}).get('state') == 'failed'
                and row['lastOperation'].get('result', {}).get('effectAdmitted') is False):
            result = {'ok': True, 'status': 'removed',
                      'message': 'No guest was admitted. Its local operation receipts are retained.'}
        else:
            candidate = ({'sandboxEnginePrefix': engine_prefix(home)}
                         if action == 'start' and 'sandboxPackage' in config and os.name == 'posix'
                         and 'sandboxEnginePrefix' not in row else {})
            row = owner.save(home, row, pendingRequest=request['requestId'], backendAdmitted=True, **candidate)
            dispatched = True
            result = owner.invoke(config, home, row, action, args)
        state = ('completed' if result.get('ok') else 'failed' if result.get('effectAdmitted') is False
                 or result.get('commandCompleted') else 'outcome_unknown')
        request = app.operations.requests.finish(request, state, resourceId=row['id'], result=result,
            message=result.get('message', 'The result is retained; this request will not replay.'))
        row = project(home, row, request)
        _sync_guest_reach(app, row, config, action=action)
    except BaseException as exc:
        recorded = app.operations.requests.read(sid, request['requestId'])
        if owner.confirmed_result(row, recorded):
            request = recorded
            if locked:
                row = project(home, row, recorded)
        else:
            result = {'ok': False, 'status': 'unknown' if dispatched else 'not-started',
                      'message': 'Sandbox did not return a confirmed result. Inspect the original environment; nothing was replayed.' if dispatched else str(exc)[:500]}
            if not dispatched:
                result.update(effectAdmitted=False, code='environment_lock_contended' if isinstance(exc, LockTimeout) else 'sandbox_not_admitted')
            request = app.operations.requests.finish(request, 'outcome_unknown' if dispatched else 'failed',
                resourceId=row['id'], result=result, message=result['message'])
            if locked:
                row = project(home, row, request)
        if locked and ((dispatched and action == 'stop') or row.get('environmentState') != 'running'):
            _sync_guest_reach(app, row, config, action=action)
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
    finally:
        if locked:
            lock.release()
    return {'resource': public(home, row), 'request': request}


def observe(app, row, config):
    """Ordinary list observes only a known identity, never scans or acquires."""
    from . import task_environments as owner
    if not row.get('sandboxBinding') or row.get('pendingRequest') or row['status'] == 'retired':
        if row['status'] == 'retired':
            _detach_environment_guest_reach(app, row.get('id'))
        return public(app.data_dir, row)
    try:
        with FileLock(str(app.data_dir / 'workspace-resources' / ('environment-' + row['id'] + '.lock')), timeout=0):
            row = owner.get(app.data_dir, row['sessionId'], row['id'])
            selected = owner.resolve_configuration(app, row, config)
            observed = owner.invoke(selected, app.data_dir, row, 'read', {})
            observed_status = observed.get('status', 'unknown')
            if not observed.get('ok') or observed_status != 'running':
                _detach_environment_guest_reach(app, row.get('id'))
            # Passive reads do not accept a different generation or repair receipts.
            return public(app.data_dir, {**row,
                'observation': {'status': 'observed' if observed.get('ok') else 'unverified',
                                'environmentState': observed_status},
                **({'sandboxReadiness': observed['readiness']} if observed.get('ok') else {})})
    except (OSError, ValueError, TimeoutError, LockTimeout):
        return public(app.data_dir, {**row, 'observation': {'status': 'unverified'}})
