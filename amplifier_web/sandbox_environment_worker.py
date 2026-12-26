"""Private JSON worker using only Sandbox Computer's public 0.21 library.

No engine imports, host shell or model credentials; only explicit timed-out stop
reconciliation uses public lib.recover.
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
DEFAULT_PRESET = 'ubuntu-command'
ALLOWED_PRESETS = ('ubuntu-command', 'ubuntu-reach-dtu')


def _validated_preset(payload):
    raw = payload.get('preset')
    if raw is None:
        return DEFAULT_PRESET
    if not isinstance(raw, str) or raw not in ALLOWED_PRESETS:
        raise ValueError('Choose a supported Ubuntu setup preset.')
    return raw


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


def setup_state(payload, lib):
    explicit = payload.get('stateRoot')
    state = Path(explicit) if explicit else lib.state_location()
    if not state.is_absolute() or '..' in state.parts or any(p.is_symlink() for p in (state, *state.parents)):
        raise ValueError('The Sandbox location is not a direct absolute directory.')
    if explicit or state.exists():
        info = state.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('The Sandbox directory is not private to this account.')
    return state


def setup_identity(state, expected=None):
    """Witness existing private objects, never initialize a missing registry."""
    directory, registry = state.lstat(), (state / 'registry.sqlite3').lstat()
    if (not stat.S_ISDIR(directory.st_mode) or not stat.S_ISREG(registry.st_mode)
            or directory.st_uid != os.getuid() or registry.st_uid != os.getuid()
            or directory.st_mode & 0o077 or registry.st_mode & 0o077
            or registry.st_nlink != 1 or registry.st_size == 0):
        raise ValueError('The original private Sandbox registry could not be confirmed.')
    identity = {'rootDevice': directory.st_dev, 'rootInode': directory.st_ino,
                'registryDevice': registry.st_dev, 'registryInode': registry.st_ino}
    if expected is not None and (not isinstance(expected, dict) or expected != identity
                                or any(type(item) is not int for item in expected.values())):
        raise ValueError('The original Sandbox directory or registry was replaced. Its setup was not repeated.')
    return identity


def setup_check(payload, lib):
    """Explicit prerequisite observation; Store initialization belongs to this action."""
    _validated_preset(payload)
    state = setup_state(payload, lib)
    expected = payload.get('stateIdentity')
    if expected is not None:
        setup_identity(state, expected)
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
        spec = baseline.get('spec') if isinstance(baseline.get('spec'), dict) else {}
        provenance = baseline.get('provenance') if isinstance(baseline.get('provenance'), dict) else {}
        choices.append({'id': candidate['id'], 'baselineId': identity['id'], 'baselineRevision': identity['revision'],
            'token': hashlib.sha256(json.dumps(baseline, sort_keys=True).encode()).hexdigest(),
            'label': ' '.join(str(candidate.get(key) or '') for key in ('guest_os', 'guest_release', 'guest_architecture')).strip(),
            'available': not reasons, 'reasons': reasons[:16],
            'reachChannel': bool(spec.get('reach_channel')),
            'previewChannel': bool(spec.get('preview_channel')),
            'networkProxy': bool(spec.get('network_proxy')),
            'provisioned': bool(not spec.get('answer_iso') and provenance.get('provisioned_stack') == 'reach-chromium-docker-dtu')})
    identity = setup_identity(state, expected) if payload.get('captureIdentity') or expected is not None else None
    return {'ok': True, 'stateRoot': str(state), 'guestReady': False,
            **({'stateIdentity': identity} if payload.get('captureIdentity') else {}),
            'engines': [{key: item.get(key) for key in ('name', 'installed', 'host_compatible', 'accelerator_accessible')} for item in engines],
            'choices': choices,
            'reason': ('Choose a prepared starting image. Guest readiness is checked only when work starts.' if choices else
                       'No usable starting image was found. Set up Sandbox to prepare Ubuntu for this computer.')}


def setup_source(payload, lib):
    """Continue one public source operation without bypassing its import receipt."""
    from sandbox_computer.schemas import SandboxComputerError
    preset = _validated_preset(payload)
    state = setup_state(payload, lib)
    expected = payload.get('stateIdentity')
    if expected is None:
        raise ValueError('The original Sandbox registry identity is missing. Its setup was not repeated.')
    setup_identity(state, expected)
    operation = payload.get('sourceOperationId')
    if not isinstance(operation, str) or not re.fullmatch(r'amplifier-setup-[0-9a-f]{32}', operation):
        raise ValueError('The original Ubuntu setup identity is missing.')
    name = 'amplifier-ubuntu-' + operation[-32:]
    args = {'name': name, 'operation_id': operation, 'preset': preset, 'state_root': state}
    def onboard(action):
        setup_identity(state, expected)
        try:
            return plain(lib.source_onboard(**args, action=action))
        finally:
            setup_identity(state, expected)
    prepare = payload['action'] == 'setup-prepare'
    if payload['action'] == 'setup-recover':
        try:
            value = onboard('status')
        except SandboxComputerError as error:
            if error.code != 'onboarding-not-found':
                raise
            # Only this typed answer from the same existing registry proves no
            # import record. Public apply reacquires the source lock, rereads the
            # exact operation and commits its receipt before any image import.
            # Cached seed/media reuse is the source owner's existing behavior.
            prepare = True
        if not prepare and value.get('stage') in {'importing', 'baking'}:
            # The public owner rechecks the exact original fingerprint and
            # finalizes a uniquely committed import or tears down an interrupted
            # preparation bake without repeating downloads.
            value = onboard('reconcile')
        if not prepare and value.get('stage') == 'abandoned':
            # Only a cleanly abandoned preparation bake retries apply under the
            # same operation_id without replacing its saved identity.
            value = onboard('apply')
    if prepare:
        plan = onboard('plan')
        if plan.get('action') == 'plan':
            planned_preset = plan.get('preset', {})
            missing = planned_preset.get('missing_prerequisites') if isinstance(planned_preset, dict) else None
            if (not isinstance(planned_preset, dict) or planned_preset.get('preset') != preset
                    or not isinstance(missing, list)
                    or len(missing) > 32 or any(not isinstance(item, str) or len(item) > 1000 for item in missing)
                    or plan.get('eligible_declarations') is not True):
                raise ValueError('The fixed Ubuntu setup plan could not be confirmed.')
            if missing:
                return {'ok': True, 'stateRoot': str(state), 'source': {'stage': 'blocked',
                    'reason': 'Ubuntu setup needs: ' + '; '.join(missing), 'missingPrerequisites': missing}}
            value = onboard('apply')
        else:
            value = plan
    if (value.get('operation_id') != operation or value.get('baseline_name') != name
            or value.get('preset') != preset
            or value.get('stage') not in {'imported-unobserved', 'observed-instance'}
            or not isinstance(value.get('baseline_id'), str) or not 1 <= len(value['baseline_id']) <= 200
            or type(value.get('revision')) is not int or value['revision'] < 1):
        raise RuntimeError('The original Ubuntu import is not confirmed. Its records were kept; no import was repeated.')
    return {'ok': True, 'stateRoot': str(state), 'source': {
        'preset': preset, 'stage': value['stage'],
        'baselineId': value['baseline_id'], 'baselineRevision': value['revision']}}


def _baseline_capabilities(lib, state, baseline_id, baseline_revision):
    """Best-effort projection of reachChannel and accelerator from the matched baseline spec."""
    baselines_fn = getattr(lib, 'baselines', None)
    if not callable(baselines_fn):
        return None
    try:
        items = baselines_fn(state_root=state)
    except Exception:
        return None
    for item in items or ():
        raw = plain(item)
        if not isinstance(raw, dict):
            continue
        if raw.get('id') == baseline_id and raw.get('revision') == baseline_revision:
            spec = raw.get('spec') if isinstance(raw.get('spec'), dict) else {}
            reach_channel = bool(spec.get('reach_channel'))
            raw_accel = spec.get('accelerator')
            accelerator = (
                raw_accel.strip()
                if isinstance(raw_accel, str) and raw_accel.strip()
                else None
            )
            return reach_channel, accelerator
    return None


def bind(value, payload, *, advancing=False, baseline_capabilities=None):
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
    if baseline_capabilities is not None:
        reach_channel, accelerator = baseline_capabilities
        binding['reachChannel'] = bool(reach_channel)
        binding['accelerator'] = (
            accelerator.strip()
            if isinstance(accelerator, str) and accelerator.strip()
            else None
        )
    else:
        prior_reach = prior.get('reachChannel') if isinstance(prior, dict) else None
        prior_accel = prior.get('accelerator') if isinstance(prior, dict) else None
        binding['reachChannel'] = prior_reach if type(prior_reach) is bool else False
        binding['accelerator'] = (
            prior_accel.strip()
            if isinstance(prior_accel, str) and prior_accel.strip()
            else None
        )
    prefix = value.get('connection', {}).get('engine_prefix')
    if prefix is not None:
        if (not isinstance(prefix, str) or not Path(prefix).is_absolute()
                or '..' in Path(prefix).parts or '\x00' in prefix):
            raise ValueError('The Sandbox engine dependency is invalid.')
        binding['enginePrefix'] = prefix
    return binding


def result(value, payload, *, advancing=False, inspected=False, baseline_capabilities=None):
    binding = bind(value, payload, advancing=advancing, baseline_capabilities=baseline_capabilities)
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


def _maybe_reconcile_stopped(lib, value, bound, owner, state, payload):
    """Reconcile a timed-out stop via public lib.recover once the VM has exited."""
    recover_fn = getattr(lib, 'recover', None)
    if value.get('pending_action') != 'stop' or not callable(recover_fn):
        return value, bound, False
    try:
        report = plain(recover_fn(bound['id'], owner, generation=bound['generation'],
                                  resolution='reconcile', state_root=state))
    except Exception:
        return value, bound, False
    recovered = plain(report.get('instance')) if isinstance(report, dict) else None
    recovered_bound = bind(recovered, {**payload, 'sandboxBinding': bound}, advancing=True)
    if recovered.get('pending_action') is not None:
        return value, bound, False
    observed = plain(lib.inspect(bound['id'], state_root=state))
    rebound = bind(observed, {**payload, 'sandboxBinding': recovered_bound})
    return observed, rebound, observed.get('pending_action') is None


def execute_call(payload, lib):
    included = payload.get('sandboxPackage')
    if included is not None and included != included_contract():
        return refusal('sandbox_contract_unqualified', 'This Sandbox library contract is not supported.')
    version = lib.version()
    if not (included_version(version) if included is not None else version == '0.21.0'):
        return refusal('sandbox_version_unqualified', 'This adapter requires its selected Sandbox Computer library.')
    action = payload['action']
    if action in {'setup-check', 'setup-prepare', 'setup-recover'}:
        _validated_preset(payload)
    if ((action in {'setup-check', 'setup-prepare', 'setup-recover'} and os.name == 'nt')
            or payload.get('sandbox', {}).get('kind') == 'windows-desktop'):
        from amplifier_web.sandbox_native_desktop import execute
        return execute({**payload, 'action': 'setup-check'} if action.startswith('setup-') else payload, lib)
    if action == 'setup-check':
        return setup_check(payload, lib)
    if action in {'setup-prepare', 'setup-recover'}:
        return setup_source(payload, lib)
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
        caps = _baseline_capabilities(lib, state, binding['baseline_id'], binding['baseline_revision'])
        return result(observed, {**payload, 'sandboxBinding': binding}, inspected=True, baseline_capabilities=caps)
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
        caps = _baseline_capabilities(lib, state, matched[0].get('baseline_id'), matched[0].get('baseline_revision'))
        return result(matched[0], payload, inspected=True, baseline_capabilities=caps)
    value = plain(lib.inspect(prior['id'], state_root=state))
    try:
        bound = bind(value, payload, advancing=action == 'reconcile')
        reconciled_stop = False
        if action in {'reconcile', 'stop', 'remove'} and value.get('pending_action') == 'stop':
            value, bound, reconciled_stop = _maybe_reconcile_stopped(lib, value, bound, owner, state, payload)
    except ValueError as exc:
        return refusal('sandbox_identity_changed', str(exc))
    if action in {'read', 'reconcile'}:
        caps = _baseline_capabilities(lib, state, bound['baseline_id'], bound['baseline_revision'])
        return result(value, payload, advancing=action == 'reconcile', inspected=True, baseline_capabilities=caps)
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
        if reconciled_stop and value['state'] == 'stopped':
            return result(value, payload, advancing=True, inspected=True)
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


_SETUP_ERROR_MESSAGES: dict[str, str] = {
    'reach-dtu-bake-failed': 'Preparing the Ubuntu browser and container image failed during one-time setup. Check outbound internet access and free disk space, then continue setup.',
    'bake-cleanup-unresolved': 'Could not confirm cleanup of an interrupted Ubuntu setup VM. Existing records were kept; check for any remaining setup VM process before continuing setup.',
    'resource-release-unverified': 'Could not confirm that the temporary Ubuntu setup VM exited cleanly. Existing records were kept; check for any remaining setup VM process before continuing setup.',
    'insufficient-storage': 'Not enough free disk space is available to prepare this Ubuntu image. Free disk space and try setup again.',
    'missing-prerequisite': 'A required Sandbox prerequisite is missing on this computer. Check prerequisites and try setup again.',
    'operation-busy': 'Another Sandbox setup operation is already in progress. Wait for it to finish before continuing.',
    'operation-conflict': 'A conflicting Sandbox setup operation already exists. Continue or inspect the original setup instead of starting a new one.',
    'invalid-preset': 'Choose a supported Ubuntu setup preset.',
    'network-unavailable': 'Outbound network access is unavailable for Ubuntu image preparation. Check your internet connection and continue setup.',
    'download-failed': 'Downloading the verified Ubuntu setup files failed. Check your internet connection and continue setup.',
    'source-download-failed': 'Downloading the verified Ubuntu setup files failed. Check your internet connection and continue setup.',
    'source-fetch-failed': 'Fetching the verified Ubuntu setup files failed. Check your internet connection and continue setup.',
    'source-unavailable': 'The Ubuntu setup source is currently unavailable. Check your internet connection and try setup again.',
    'checksum-mismatch': 'Downloaded Ubuntu setup files failed integrity verification. Retry setup to download a verified copy.',
    'source-hash-mismatch': 'Downloaded Ubuntu setup files failed integrity verification. Retry setup to download a verified copy.',
    'onboarding-recovery-required': 'An earlier Ubuntu setup needs recovery before continuing. Continue the original setup to inspect it.',
    'download-recovery-required': 'An earlier Ubuntu download was interrupted. Continue the original setup to inspect it.',
    'invalid-source': 'The Ubuntu setup source metadata could not be verified.',
}


def _setup_error_response(error):
    code = getattr(error, 'code', None)
    if not isinstance(code, str) or code not in _SETUP_ERROR_MESSAGES:
        return None
    return {'ok': False, 'errorCode': code, 'error': _SETUP_ERROR_MESSAGES[code]}


def main():
    # Library exceptions may include paths/guest content. Keep only a fixed
    # message for general calls; known SandboxComputerError setup codes map to
    # fixed host-authored guidance without forwarding raw exception strings.
    payload = None
    try:
        payload = json.loads(sys.stdin.buffer.read(128 * 1024))
        from sandbox_computer import lib
        value = execute_call(payload, lib)
    except Exception as exc:
        value = None
        if isinstance(payload, dict) and payload.get('action') in {'setup-prepare', 'setup-recover'}:
            try:
                from sandbox_computer.schemas import SandboxComputerError
            except ImportError:
                SandboxComputerError = ()
            if isinstance(exc, SandboxComputerError):
                value = _setup_error_response(exc)
        if value is None:
            value = {'ok': False, 'status': 'unknown', 'code': 'sandbox_result_unconfirmed',
                     'message': 'Sandbox did not confirm the operation. Inspect its retained owner and original result; nothing was replayed.'}
    print(json.dumps(value))


if __name__ == '__main__':
    main()
