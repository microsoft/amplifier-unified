"""Private JSON worker using only Sandbox Computer's public 0.21 library.

No engine imports, host shell, model credentials, setup or automatic recovery.
The host resource owner supplies the installed interpreter and retained identity.
"""
from __future__ import annotations

import json
import hashlib
import os
from pathlib import Path
import re
import stat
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


def setup_check(payload, lib):
    """Explicit prerequisite observation; Store initialization belongs to this action."""
    explicit = payload.get('stateRoot')
    state = Path(explicit) if explicit else lib.state_location()
    if not state.is_absolute() or '..' in state.parts or any(p.is_symlink() for p in (state, *state.parents)):
        raise ValueError('The Sandbox location is not a direct absolute directory.')
    if explicit or state.exists():
        info = state.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('The Sandbox directory is not private to this account.')
    # These public calls may initialize/upgrade the library registry. Never use
    # them from passive Settings reads, and never import its private Store.
    engines = [plain(item) for item in lib.engines(state_root=state)]
    inventory = plain(lib.inventory(state_root=state))
    baselines = [plain(item) for item in lib.baselines(state_root=state)]
    if len(engines) > 16 or len(baselines) > 64 or len(inventory['candidates']) > 64:
        return refusal('sandbox_setup_inventory_limit', 'The saved Sandbox inventory is too large for this chooser. Use Sandbox’s existing baseline controls to inspect it.')
    choices = []
    for candidate in inventory['candidates']:
        identity = candidate['baseline']
        baseline = next((item for item in baselines if item['id'] == identity['id'] and item['revision'] == identity['revision']), None)
        if not baseline or any(baseline.get(key) for key in ('retired', 'purged', 'quarantine', 'purge_pending')):
            continue
        reasons = list(candidate.get('missing_prerequisites', []))
        if identity['fidelity'] != 'prepared' or 'automation' not in candidate['profiles'] or 'exec' not in candidate['operations']:
            reasons.append('This starting image needs a prepared guest command connection before it can run work.')
        if candidate.get('license_eligible') is not True or candidate.get('no_charge') is not True:
            reasons.append('Review this image’s existing licensing and cost approval in Sandbox before using it.')
        choices.append({'id': candidate['id'], 'baselineId': identity['id'], 'baselineRevision': identity['revision'],
            'token': hashlib.sha256(json.dumps(baseline, sort_keys=True).encode()).hexdigest(),
            'label': ' '.join(str(candidate.get(key) or '') for key in ('guest_os', 'guest_release', 'guest_architecture')).strip(),
            'available': not reasons, 'reasons': reasons[:16]})
    return {'ok': True, 'stateRoot': str(state), 'guestReady': False,
            'engines': [{key: item.get(key) for key in ('name', 'installed', 'host_compatible', 'accelerator_accessible')} for item in engines],
            'choices': choices,
            'reason': ('Choose a prepared starting image. Guest readiness is checked only when work starts.' if choices else
                       'No usable prepared starting image was found. Prepare an image with Sandbox’s supported setup, then check again. Amplifier does not install engines or download images here.')}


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
    binding = {key: value.get(key) for key in (
        'id', 'operation_id', 'owner', 'generation', 'baseline_id', 'baseline_revision',
        'retention', 'network', 'profile', 'state', 'pending_action')}
    prefix = value.get('connection', {}).get('engine_prefix')
    if prefix is not None:
        if (not isinstance(prefix, str) or not Path(prefix).is_absolute()
                or '..' in Path(prefix).parts or '\x00' in prefix):
            raise ValueError('The Sandbox engine dependency is invalid.')
        binding['enginePrefix'] = prefix
    return binding


def result(value, payload, *, advancing=False, inspected=False):
    binding = bind(value, payload, advancing=advancing)
    if inspected:
        # Only public inspection projects the actual dependency. Raw lifecycle
        # results may omit it even when a stopped guest still needs its tools.
        binding.setdefault('enginePrefix', None)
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
    if ((action == 'setup-check' and os.name == 'nt')
            or payload.get('sandbox', {}).get('kind') == 'windows-desktop'):
        from amplifier_web.sandbox_native_desktop import execute
        return execute(payload, lib)
    if action == 'setup-check':
        return setup_check(payload, lib)
    state = Path(payload['sandbox']['stateRoot'])
    owner = payload['sandboxOwner']
    prior = payload.get('sandboxBinding')
    if action == 'start':
        selected = payload['sandbox']
        value = plain(lib.acquire(selected['baselineId'], payload['operationId'], owner,
            revision=selected['baselineRevision'], retention=selected['retention'],
            network=selected['network'], profile=selected['profile'], state_root=state))
        binding = bind(value, payload)
        observed = plain(lib.inspect(binding['id'], state_root=state))
        return result(observed, {**payload, 'sandboxBinding': binding}, inspected=True)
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
        return result(matched[0], payload, inspected=True)
    value = plain(lib.inspect(prior['id'], state_root=state))
    try:
        bound = bind(value, payload, advancing=action == 'reconcile')
    except ValueError as exc:
        return refusal('sandbox_identity_changed', str(exc))
    if action in {'read', 'reconcile'}:
        return result(value, payload, advancing=action == 'reconcile', inspected=True)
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
