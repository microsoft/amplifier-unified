"""Native Windows desktop operations through the included Sandbox library.

The library owns the desktop, native command bounds and private operation files.
The existing task owner calls this on its settled work thread; no second helper
Job may terminate a desktop merely because its launch command has returned.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import uuid

KIND = 'windows-desktop'
OPERATIONS = ('open', 'reconcile', 'remove')


def selected(value):
    return isinstance(value, dict) and value.get('kind') == KIND


def setup_check(payload, lib):
    from . import test_origin_files as files
    root = Path(payload['stateRoot'])
    with files.directory(root, create=True, private=True):
        observed = lib.windows_sandbox('discover')
    engine = observed['engine']
    available = (engine.get('host_compatible') is True and engine.get('installed') is True
                 and 'native-start' in engine.get('operations', ()))
    policy = {'kind': KIND, 'memoryMb': 4096, 'network': 'none', 'retention': 'destroy',
              'profile': 'installer', 'name': 'Windows desktop', 'location': 'This computer'}
    return {'ok': True, 'stateRoot': str(root), 'guestReady': False, 'engines': [engine],
            'choices': [{'id': KIND, 'label': 'Windows desktop', 'available': available,
                         'token': hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest(),
                         'settings': policy,
                         'reasons': [] if available else ['Enable Windows Sandbox in Windows Features and install its current client, then check again.']}],
            'reason': ('Windows Sandbox creates a disposable desktop. Closing it discards its contents. '
                       'Creating it checks the enabled feature; no desktop has been started.' if available else
                       'Windows Sandbox needs an eligible Windows edition, its enabled feature and current client. '
                       'Amplifier does not enable features or restart this computer.')}


def binding(value, payload, configuration):
    if (not isinstance(value, dict) or value.get('owner') != payload['sandboxOwner']
            or value.get('operation_id') != payload['operationId']
            or value.get('configuration') != configuration or value.get('installer_io')):
        raise ValueError('The Windows desktop does not match its original owner and input policy.')
    identity = str(uuid.UUID(value['id']))
    if identity != value['id']:
        raise ValueError('The Windows desktop identity is invalid.')
    result = {key: value[key] for key in ('id', 'owner', 'operation_id', 'fingerprint')}
    result['kind'] = KIND
    result['configurationSha256'] = hashlib.sha256(configuration.encode()).hexdigest()
    prior = payload.get('sandboxBinding')
    if prior is not None and result != prior:
        raise ValueError('The Windows desktop identity or input policy changed.')
    return result


def result(value, payload, configuration):
    bound = binding(value, payload, configuration)
    state = value.get('state')
    return {'ok': state in {'present', 'absent', 'destroyed'},
            'status': {'present': 'running', 'destroyed': 'removed'}.get(state, 'absent' if state == 'absent' else 'unknown'),
            'sandbox': bound,
            'readiness': {'guestAgentObserved': False, 'displayChannelObserved': False,
                          'nativeSessionPresent': state == 'present',
                          'osReady': False, 'applicationReady': False, 'sourceCopied': False}}


def execute(payload, lib):
    from .sandbox_environment_worker import refusal
    action = payload['action']
    if action == 'setup-check':
        return setup_check(payload, lib)
    if action not in {'start', 'read', *OPERATIONS}:
        return refusal('sandbox_desktop_operation_unavailable',
                       'This Windows desktop can be opened, inspected, or closed and discarded. '
                       'It does not support guest commands or a retained Stop.')
    selected = payload['sandbox']
    configuration = lib.windows_sandbox('config', memory_mb=selected['memoryMb'])['configuration']
    args = {'owner': payload['sandboxOwner'], 'operation_id': payload['operationId'],
            'state_root': Path(selected['stateRoot'])}
    if action == 'start':
        return result(lib.windows_sandbox('start', memory_mb=selected['memoryMb'], **args), payload, configuration)
    prior = payload.get('sandboxBinding')
    if not prior:
        # The public tool resolves this original operation. Never derive its
        # private record name here or call start to recover an uncertain launch.
        if action != 'reconcile':
            return refusal('sandbox_identity_unconfirmed', 'Inspect the original desktop creation first.')
    else:
        args['session_id'] = prior['id']
    value = lib.windows_sandbox('inspect', **args)
    observed = result(value, payload, configuration)
    if action in {'read', 'reconcile'}:
        return observed
    if not observed['ok']:
        return observed
    if action == 'open' and value['state'] != 'present':
        return refusal('sandbox_desktop_absent', 'This desktop has closed. Its contents cannot be resumed.')
    if action == 'remove' and value['state'] == 'destroyed':
        return observed
    return result(lib.windows_sandbox('connect' if action == 'open' else 'destroy', **args), payload, configuration)
