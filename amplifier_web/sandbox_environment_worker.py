"""Private JSON worker using only Sandbox Computer's public 0.21 library.

No engine imports, host shell, model credentials, setup or automatic recovery.
The host resource owner supplies the installed interpreter and retained identity.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import sys

# Worst-case JSON escaping for two streams still fits the host's 128 KiB frame.
LIMIT = 8 * 1024
PACKAGE_NAME = 'sandbox-computer'
PACKAGE_API = '0.21'


def included_contract():
    """A public library contract, not an app generation or executable lease."""
    return {'name': PACKAGE_NAME, 'apiVersion': PACKAGE_API}


def included_version(version):
    # The dependency lock selects exact code. A patch release does not change
    # this adapter's API family or make an instance depend on an old app Python.
    return isinstance(version, str) and re.fullmatch(r'0\.21\.[0-9]+', version) is not None


def plain(value):
    return value.model_dump(mode='json') if hasattr(value, 'model_dump') else value


def refusal(code, message):
    return {'ok': False, 'effectAdmitted': False, 'status': 'not-started', 'code': code, 'message': message}


def bind(value, payload, *, advancing=False):
    selected = payload['sandbox']
    expected = {
        'operation_id': payload['operationId'], 'owner': payload['sandboxOwner'],
        'baseline_id': selected['baselineId'], 'baseline_revision': selected['baselineRevision'],
        'retention': selected['retention'], 'network': selected['network'], 'profile': selected['profile'],
    }
    if (not isinstance(value, dict) or any(value.get(k) != v for k, v in expected.items())
            or not isinstance(value.get('id'), str) or not value['id']
            or type(value.get('generation')) is not int or value['generation'] < 1):
        raise ValueError('The Sandbox identity does not match this retained owner.')
    prior = payload.get('sandboxBinding')
    if prior and (value['id'] != prior['id'] or value['generation'] < prior['generation']
                  or not advancing and value['generation'] != prior['generation']):
        raise ValueError('The Sandbox generation changed. Inspect its exact retained owner.')
    return {key: value.get(key) for key in (
        'id', 'operation_id', 'owner', 'generation', 'baseline_id', 'baseline_revision',
        'retention', 'network', 'profile', 'state', 'pending_action')}


def result(value, payload, *, advancing=False):
    binding = bind(value, payload, advancing=advancing)
    ready = value.get('connection', {}).get('readiness')
    return {'ok': value.get('state') not in {'creating', 'starting', 'failed', 'unknown'}
            and not value.get('pending_action'),
            'status': 'removed' if value['state'] == 'destroyed' else value['state'],
            'sandbox': binding,
            'readiness': {'guestAgentObserved': ready == 'guest-agent-ready',
                          'displayChannelObserved': ready == 'display-channel-only',
                          'osReady': False, 'applicationReady': False, 'sourceCopied': False}}


def execute_call(payload, lib):
    included = payload.get('sandboxPackage')
    if included is not None and included != included_contract():
        return refusal('sandbox_contract_unqualified', 'This Sandbox library contract is not supported.')
    version = lib.version()
    if not (included_version(version) if included is not None else version == '0.21.0'):
        return refusal('sandbox_version_unqualified', 'This adapter requires its selected Sandbox Computer library.')
    action = payload['action']
    state = Path(payload['sandbox']['stateRoot'])
    owner = payload['sandboxOwner']
    prior = payload.get('sandboxBinding')
    if action == 'start':
        selected = payload['sandbox']
        value = plain(lib.acquire(selected['baselineId'], payload['operationId'], owner,
            revision=selected['baselineRevision'], retention=selected['retention'],
            network=selected['network'], profile=selected['profile'], state_root=state))
        return result(value, payload)
    if not prior:
        if action != 'reconcile':
            return refusal('sandbox_identity_unconfirmed', 'Inspect the original Sandbox creation before another operation.')
        # Explicit recovery only, never the ordinary list/poll path. The public
        # library owns its inventory; no private registry or derived ID is read.
        values = lib.instances(state_root=state)
        if len(values) > 1024:
            return refusal('sandbox_inventory_limit', 'Inspect the original creation in Sandbox; its inventory exceeds this adapter’s recovery bound.')
        matched = [plain(item) for item in values if plain(item).get('operation_id') == payload['operationId']]
        if len(matched) != 1:
            return {'ok': False, 'status': 'unknown', 'code': 'sandbox_identity_unconfirmed',
                    'message': 'The original creation has no unique observed identity. Nothing was recreated or released.'}
        return result(matched[0], payload)
    value = plain(lib.inspect(prior['id'], state_root=state))
    try:
        bound = bind(value, payload, advancing=action == 'reconcile')
    except ValueError as exc:
        return refusal('sandbox_identity_changed', str(exc))
    if action in {'read', 'reconcile'}:
        return result(value, payload, advancing=action == 'reconcile')
    if value.get('pending_action') or value.get('state') in {'creating', 'starting', 'failed', 'unknown'}:
        return refusal('sandbox_operation_unsettled', 'Sandbox has an unresolved operation. Inspect it through its existing recovery controls; no operation was repeated.')
    if action == 'execute':
        argv = payload.get('argv')
        seconds = payload.get('timeoutSeconds', 60)
        if (not isinstance(argv, list) or not 1 <= len(argv) <= 128
                or any(not isinstance(arg, str) or '\x00' in arg or len(arg) > 8192 for arg in argv)
                or type(seconds) is not int or not 1 <= seconds <= 60):
            return refusal('sandbox_command_invalid', 'Choose bounded guest argv and a timeout of at most 60 seconds.')
        if value['state'] != 'running':
            return refusal('sandbox_not_running', 'Inspect a running Sandbox before executing a command.')
        executed = plain(lib.execute(bound['id'], argv, owner, timeout=seconds,
            generation=bound['generation'], state_root=state))
        if executed.get('instance_id') != bound['id']:
            raise ValueError('The command result belongs to a different Sandbox.')
        timed_out = executed.get('timed_out') is True
        output = {}
        for name in ('stdout', 'stderr'):
            raw = executed[name].encode('utf-8')
            output[name] = raw[:LIMIT].decode('utf-8', errors='replace')
            output[name + 'Truncated'] = len(raw) > LIMIT
        return {**result(value, payload), 'ok': not timed_out and executed['exit_code'] == 0,
                'commandCompleted': not timed_out, 'status': 'unknown' if timed_out else 'running',
                'result': {**output, 'exit_code': executed['exit_code'], 'timedOut': timed_out},
                **({'message': 'The guest command timed out and may still be running. It was not cancelled or replayed.'} if timed_out else {})}
    if action == 'stop':
        if value['state'] != 'running':
            return refusal('sandbox_not_running', 'Normal stop requires the exact running Sandbox.')
        operation = 'stop'
    elif action == 'remove':
        if value['state'] != 'stopped':
            return refusal('sandbox_not_stopped', 'Stop and inspect the Sandbox before removing its disk. No forced stop was requested.')
        operation = 'destroy'
    else:
        return refusal('sandbox_operation_unavailable', 'This Sandbox adapter supports create, inspect, guest commands, normal stop and explicit removal.')
    changed = plain(lib.lifecycle(bound['id'], operation, owner,
        generation=bound['generation'], force=False, state_root=state))
    return result(changed, payload, advancing=True)


def main():
    # Library exceptions may include paths/guest content. Keep only a fixed
    # message; after dispatch a missing receipt is uncertainty, never no-effect.
    try:
        payload = json.loads(sys.stdin.buffer.read(128 * 1024))
        from sandbox_computer import lib
        value = execute_call(payload, lib)
    except Exception:
        value = {'ok': False, 'status': 'unknown', 'code': 'sandbox_result_unconfirmed',
                 'message': 'Sandbox did not confirm the operation. Inspect its retained owner and original result; nothing was replayed.'}
    print(json.dumps(value))


if __name__ == '__main__':
    main()
