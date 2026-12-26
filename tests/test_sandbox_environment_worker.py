"""Public-library provider calls with no engine, guest or model effects."""
from copy import deepcopy
import os

import pytest

from amplifier_web import sandbox_environment_worker as worker


def payload(action='start'):
    return {'action': action, 'operationId': 'operation-one', 'sandboxOwner': 'owner-one',
            'sandbox': {'stateRoot': '/private/sandbox', 'baselineId': 'ubuntu',
                'baselineRevision': 2, 'retention': 'persistent', 'network': 'none',
                'profile': 'automation', 'name': 'Ubuntu', 'location': 'Build computer'}}


class Library:
    def __init__(self):
        self.calls = []
        self.value = {'id': 'sb-original', 'operation_id': 'operation-one', 'owner': 'owner-one',
            'baseline_id': 'ubuntu', 'baseline_revision': 2, 'generation': 2,
            'retention': 'persistent', 'network': 'none', 'profile': 'automation',
            'state': 'running', 'pending_action': None,
            'connection': {'readiness': 'guest-agent-ready', 'private_socket': '/not-public'}}
        self.execution = {'instance_id': 'sb-original', 'exit_code': 0,
                          'stdout': 'ok', 'stderr': '', 'timed_out': False}

    def version(self):
        return '0.21.0'

    def acquire(self, *args, **kwargs):
        self.calls.append(('acquire', args, kwargs))
        value = deepcopy(self.value)
        value['connection'].pop('engine_prefix', None)  # Public inspect owns this projection.
        return value

    def inspect(self, *args, **kwargs):
        self.calls.append(('inspect', args, kwargs))
        return deepcopy(self.value)

    def instances(self, **kwargs):
        self.calls.append(('instances', (), kwargs))
        return [deepcopy(self.value)]

    def execute(self, *args, **kwargs):
        self.calls.append(('execute', args, kwargs))
        return deepcopy(self.execution)

    def lifecycle(self, identity, action, owner, **kwargs):
        self.calls.append(('lifecycle', (identity, action, owner), kwargs))
        self.value.update(generation=self.value['generation'] + 1,
                          state='stopped' if action == 'stop' else 'destroyed')
        value = deepcopy(self.value)
        value['connection'].pop('engine_prefix', None)
        return value


def owned(lib, action):
    request = payload(action)
    request['sandboxBinding'] = worker.bind(lib.value, request)
    return request


def test_create_pins_public_baseline_operation_owner_and_reports_only_observed_readiness():
    lib = Library()
    result = worker.execute_call(payload(), lib)
    call, args, kwargs = lib.calls[0]
    assert call == 'acquire' and args == ('ubuntu', 'operation-one', 'owner-one')
    assert kwargs['revision'] == 2 and kwargs['retention'] == 'persistent'
    assert result['sandbox']['id'] == 'sb-original'
    assert result['readiness'] == {'guestAgentObserved': True, 'displayChannelObserved': False,
                                 'osReady': False, 'applicationReady': False, 'sourceCopied': False}
    assert 'connection' not in result['sandbox']


def test_acquire_observes_actual_engine_dependency_without_repeating_effect():
    lib = Library()
    lib.value['connection']['engine_prefix'] = '/owned/older-runtime/runtime/sandbox'
    result = worker.execute_call(payload(), lib)
    assert result['sandbox']['enginePrefix'] == '/owned/older-runtime/runtime/sandbox'
    assert [call[0] for call in lib.calls] == ['acquire', 'inspect']
    assert 'private_socket' not in result['sandbox']


@pytest.mark.parametrize('change', [{'id': 'replacement'}, {'generation': 3}])
def test_acquire_readback_cannot_bind_a_different_guest_or_generation(change):
    lib = Library()
    original = lib.inspect
    lib.inspect = lambda *args, **kwargs: {**original(*args, **kwargs), **change}
    with pytest.raises(ValueError, match='generation changed'):
        worker.execute_call(payload(), lib)
    assert [call[0] for call in lib.calls] == ['acquire', 'inspect']


@pytest.mark.parametrize('field,value', [('owner', 'other'), ('operation_id', 'other'),
    ('baseline_revision', 3), ('baseline_id', 'other'), ('retention', 'destroy'),
    ('network', 'internet-only'), ('profile', 'installer'), ('id', 'replacement'), ('generation', 3)])
def test_changed_binding_never_mutates(field, value):
    lib = Library()
    request = owned(lib, 'stop')
    lib.value[field] = value
    result = worker.execute_call(request, lib)
    assert result['ok'] is False and result['effectAdmitted'] is False
    assert [call[0] for call in lib.calls] == ['inspect']


def test_explicit_inspection_can_recover_original_identity_but_never_acquires():
    lib = Library()
    result = worker.execute_call(payload('reconcile'), lib)
    assert result['sandbox']['id'] == 'sb-original'
    assert [call[0] for call in lib.calls] == ['instances']
    lib.calls.clear()
    assert worker.execute_call(payload('read'), lib)['effectAdmitted'] is False
    assert not lib.calls


def test_explicit_inspection_accepts_later_same_owner_generation_without_mutation():
    lib = Library()
    request = owned(lib, 'reconcile')
    lib.value.update(generation=3, state='stopped')
    result = worker.execute_call(request, lib)
    assert result['sandbox']['generation'] == 3 and result['status'] == 'stopped'
    assert [call[0] for call in lib.calls] == ['inspect']


@pytest.mark.parametrize('state,pending', [('running', None), ('unknown', None), ('stopped', 'destroy')])
def test_removal_requires_exact_stopped_settled_guest(state, pending):
    lib = Library()
    lib.value.update(state=state, pending_action=pending)
    result = worker.execute_call(owned(lib, 'remove'), lib)
    assert result['effectAdmitted'] is False
    assert [call[0] for call in lib.calls] == ['inspect']


def test_stop_then_explicit_removal_uses_same_generation_and_never_forces():
    lib = Library()
    stopped = worker.execute_call(owned(lib, 'stop'), lib)
    request = {**payload('remove'), 'sandboxBinding': stopped['sandbox']}
    removed = worker.execute_call(request, lib)
    assert removed['status'] == 'removed'
    calls = [call for call in lib.calls if call[0] == 'lifecycle']
    assert [call[1] for call in calls] == [('sb-original', 'stop', 'owner-one'), ('sb-original', 'destroy', 'owner-one')]
    assert [call[2]['generation'] for call in calls] == [2, 3]
    assert all(call[2]['force'] is False for call in calls)


def test_command_timeout_is_unknown_and_output_is_bounded():
    lib = Library()
    lib.execution.update(timed_out=True, stdout='x' * (worker.LIMIT + 20))
    request = {**owned(lib, 'execute'), 'argv': ['/bin/echo', 'ok'], 'timeoutSeconds': 2}
    result = worker.execute_call(request, lib)
    assert result['ok'] is False and result['commandCompleted'] is False
    assert result['status'] == 'unknown' and result['result']['stdoutTruncated'] is True
    assert len(result['result']['stdout']) == worker.LIMIT
    call = lib.calls[-1]
    assert call[1] == ('sb-original', ['/bin/echo', 'ok'], 'owner-one')
    assert call[2]['generation'] == 2 and call[2]['timeout'] == 2


def test_display_channel_never_claims_guest_or_application_readiness():
    lib = Library()
    lib.value['connection'] = {'readiness': 'display-channel-only'}
    result = worker.execute_call(payload(), lib)
    assert result['readiness']['displayChannelObserved'] is True
    assert result['readiness']['guestAgentObserved'] is False
    assert result['readiness']['applicationReady'] is False


def test_version_mismatch_is_pre_effect_refusal():
    lib = Library()
    lib.version = lambda: '0.20.0'
    assert worker.execute_call(payload(), lib)['effectAdmitted'] is False
    assert not lib.calls


def test_included_patch_uses_existing_instance_without_recreating_or_rebinding():
    lib = Library()
    lib.value.update(state='stopped')
    request = {**owned(lib, 'remove'), 'sandboxPackage': worker.included_contract()}
    lib.version = lambda: '0.21.1'
    result = worker.execute_call(request, lib)
    assert result['status'] == 'removed'
    assert lib.calls == [
        ('inspect', ('sb-original',), {'state_root': worker.Path('/private/sandbox')}),
        ('lifecycle', ('sb-original', 'destroy', 'owner-one'),
         {'generation': 2, 'force': False, 'state_root': worker.Path('/private/sandbox')}),
    ]


@pytest.mark.parametrize('version', ['0.20.9', '0.22.0', '0.21.0rc1', '0.21', None])
def test_included_unsupported_library_refuses_before_read_or_effect(version):
    lib = Library()
    lib.version = lambda: version
    result = worker.execute_call({**payload(), 'sandboxPackage': worker.included_contract()}, lib)
    assert result['code'] == 'sandbox_version_unqualified' and result['effectAdmitted'] is False
    assert not lib.calls


def test_managed_installation_keeps_its_existing_exact_version_boundary():
    lib = Library()
    lib.version = lambda: '0.21.1'
    assert worker.execute_call(payload(), lib)['effectAdmitted'] is False
    assert not lib.calls


def test_unrecognized_included_contract_cannot_select_the_current_library():
    lib = Library()
    result = worker.execute_call({**payload(), 'sandboxPackage': {'name': 'sandbox-computer', 'apiVersion': '0.22'}}, lib)
    assert result['code'] == 'sandbox_contract_unqualified' and not lib.calls


def setup_library(tmp_path):
    lib = Library()
    baseline = {'id': 'ubuntu', 'revision': 2, 'spec': {'fidelity': 'prepared'},
                'retired': False, 'purged': False, 'quarantine': None}
    candidate = {'id': 'ubuntu-r2', 'baseline': {'id': 'ubuntu', 'revision': 2, 'fidelity': 'prepared'},
                 'guest_os': 'linux', 'guest_release': '24.04', 'guest_architecture': 'arm64',
                 'profiles': ['automation'], 'operations': ['exec'], 'missing_prerequisites': [],
                 'license_eligible': True, 'no_charge': True}
    def call(name, result):
        def run(**kwargs):
            lib.calls.append((name, (), kwargs))
            return deepcopy(result)
        return run
    lib.state_location = lambda: tmp_path / 'default-state'
    lib.engines = call('engines', [{'name': 'qemu', 'installed': True, 'host_compatible': True,
                                  'accelerator_accessible': True}])
    lib.inventory = call('inventory', {'candidates': [candidate]})
    lib.baselines = call('baselines', [baseline])
    return lib, candidate, baseline


def test_explicit_setup_uses_public_default_location_and_never_starts_a_guest(tmp_path):
    lib, _, _ = setup_library(tmp_path)
    result = worker.execute_call({'action': 'setup-check', 'sandboxPackage': worker.included_contract()}, lib)
    assert result['stateRoot'] == str(tmp_path / 'default-state')
    assert result['choices'][0]['available'] and result['guestReady'] is False
    assert [call[0] for call in lib.calls] == ['engines', 'inventory', 'baselines']
    assert all(call[2]['state_root'] == tmp_path / 'default-state' for call in lib.calls)
    assert not (tmp_path / 'default-state').exists()  # This fake library does not initialize a registry.


@pytest.mark.parametrize('field,value', [('license_eligible', False), ('no_charge', False),
    ('missing_prerequisites', ['qemu is not installed']), ('operations', []), ('profiles', ['installer'])])
def test_setup_reports_prerequisites_without_claiming_image_or_guest_ready(tmp_path, field, value):
    lib, candidate, _ = setup_library(tmp_path)
    candidate[field] = value
    lib.inventory = lambda **kwargs: {'candidates': [candidate]}
    result = worker.setup_check({}, lib)
    assert not result['choices'][0]['available'] and result['choices'][0]['reasons']
    assert result['guestReady'] is False


@pytest.mark.parametrize('field,value', [('retired', True), ('purged', True), ('quarantine', 'hold'), ('purge_pending', {'nonce': 'one'})])
def test_setup_never_offers_retired_or_unsettled_baseline(tmp_path, field, value):
    lib, _, baseline = setup_library(tmp_path)
    baseline[field] = value
    lib.baselines = lambda **kwargs: [baseline]
    assert worker.setup_check({}, lib)['choices'] == []


@pytest.mark.skipif(os.name != 'posix', reason='Explicit Sandbox state-folder admission currently uses POSIX private ownership and modes.')
def test_setup_rejects_foreign_or_linked_explicit_folder_before_library(tmp_path):
    lib, _, _ = setup_library(tmp_path)
    folder = tmp_path / 'public'
    folder.mkdir(mode=0o755)
    folder.chmod(0o755)  # The test process may use a private umask.
    for path in [folder, tmp_path / 'missing']:
        with pytest.raises((ValueError, FileNotFoundError)):
            worker.setup_check({'stateRoot': str(path)}, lib)
    link = tmp_path / 'linked'
    link.symlink_to(folder, target_is_directory=True)
    with pytest.raises(ValueError):
        worker.setup_check({'stateRoot': str(link)}, lib)
    assert not lib.calls


def source_library(tmp_path):
    import sqlite3
    lib, _, _ = setup_library(tmp_path)
    state = tmp_path / 'private-source'
    state.mkdir(mode=0o700)
    registry = state / 'registry.sqlite3'
    with sqlite3.connect(registry) as db:
        db.execute('CREATE TABLE owned_test_identity (value TEXT)')
    registry.chmod(0o600)
    operation = 'amplifier-setup-' + 'a' * 32
    request = {'action': 'setup-prepare', 'stateRoot': str(state), 'sourceOperationId': operation,
               'stateIdentity': worker.setup_identity(state),
               'sandboxPackage': worker.included_contract()}
    imported = {'operation_id': operation, 'baseline_name': 'amplifier-ubuntu-' + 'a' * 32,
                'preset': 'ubuntu-command', 'stage': 'imported-unobserved',
                'baseline_id': 'protected-ubuntu', 'revision': 1, 'token': 'private-token'}
    plan = {'action': 'plan', 'eligible_declarations': True,
            'preset': {'preset': 'ubuntu-command', 'missing_prerequisites': []}}
    def onboard(**kwargs):
        lib.calls.append(('source', (), kwargs))
        return deepcopy(plan if kwargs['action'] == 'plan' else imported)
    lib.source_onboard = onboard
    return lib, request, plan, imported


def test_setup_prepares_only_fixed_public_ubuntu_recipe_without_boot_or_selection(tmp_path):
    lib, request, _, _ = source_library(tmp_path)
    result = worker.execute_call(request, lib)
    assert [call[2]['action'] for call in lib.calls] == ['plan', 'apply']
    assert all(call[2] == {'name': 'amplifier-ubuntu-' + 'a' * 32,
        'operation_id': request['sourceOperationId'], 'preset': 'ubuntu-command',
        'state_root': worker.Path(request['stateRoot']), 'action': call[2]['action']} for call in lib.calls)
    assert result == {'ok': True, 'stateRoot': request['stateRoot'], 'source': {
        'preset': 'ubuntu-command', 'stage': 'imported-unobserved',
        'baselineId': 'protected-ubuntu', 'baselineRevision': 1}}
    assert 'token' not in result['source']


def test_setup_captures_existing_private_identity_only_for_setup_transport(tmp_path):
    lib, request, _, _ = source_library(tmp_path)
    result = worker.execute_call({**request, 'action': 'setup-check', 'captureIdentity': True}, lib)
    assert result['stateIdentity'] == request['stateIdentity']
    assert [call[0] for call in lib.calls] == ['engines', 'inventory', 'baselines']


def test_setup_canonical_absent_operation_can_continue_same_request_before_first_import(tmp_path):
    from sandbox_computer import lib as public
    lib, request, _, _ = source_library(tmp_path)
    original = lib.source_onboard
    def onboard(**kwargs):
        if kwargs['action'] == 'status':
            lib.calls.append(('source', (), kwargs))
            # Actual public status and canonical SQLite/flock/name/error owner;
            # only later preparation calls are controlled, so no download occurs.
            return public.source_onboard(**kwargs)
        return original(**kwargs)
    lib.source_onboard = onboard
    result = worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert result['source']['stage'] == 'imported-unobserved'
    assert [call[2]['action'] for call in lib.calls] == ['status', 'plan', 'apply']
    assert {call[2]['operation_id'] for call in lib.calls} == {request['sourceOperationId']}
    assert worker.setup_identity(worker.Path(request['stateRoot'])) == request['stateIdentity']


@pytest.mark.parametrize('error_kind', ['generic-missing', 'forged-code', 'operation-busy', 'registry-unavailable',
    'onboarding-recovery-required', 'operation-conflict', 'download-recovery-required'])
def test_setup_only_accepts_typed_canonical_absence_for_continuation(tmp_path, error_kind):
    from sandbox_computer.schemas import SandboxComputerError
    lib, request, _, _ = source_library(tmp_path)
    error = (ValueError('missing') if error_kind in {'generic-missing', 'forged-code'}
             else SandboxComputerError(error_kind, 'Controlled refusal', 'Inspect original'))
    if error_kind == 'forged-code':
        error.code = 'onboarding-not-found'
    def onboard(**kwargs):
        lib.calls.append(('source', (), kwargs))
        raise error
    lib.source_onboard = onboard
    with pytest.raises(type(error)):
        worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert [call[2]['action'] for call in lib.calls] == ['status']


@pytest.mark.parametrize('change', ['deleted-registry', 'replaced-registry', 'replaced-directory', 'empty-registry'])
def test_setup_missing_or_replaced_private_state_never_initializes_or_resumes(tmp_path, change):
    lib, request, _, _ = source_library(tmp_path)
    state = worker.Path(request['stateRoot'])
    registry = state / 'registry.sqlite3'
    if change == 'deleted-registry':
        registry.unlink()
    elif change == 'empty-registry':
        registry.write_bytes(b'')
    elif change == 'replaced-registry':
        registry.rename(state / 'retained-original.sqlite3')
        registry.write_bytes(b'Changed registry object')
        registry.chmod(0o600)
    else:
        state.rename(tmp_path / 'retained-original-state')
        state.mkdir(mode=0o700)
        registry.write_bytes(b'Changed state directory and registry')
        registry.chmod(0o600)
    with pytest.raises((ValueError, OSError)):
        worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert not lib.calls
    if change == 'deleted-registry':
        assert not registry.exists()


def test_setup_canonical_absence_does_not_hide_registry_replacement_during_status(tmp_path):
    from sandbox_computer.schemas import SandboxComputerError
    lib, request, _, _ = source_library(tmp_path)
    def onboard(**kwargs):
        lib.calls.append(('source', (), kwargs))
        registry = worker.Path(request['stateRoot']) / 'registry.sqlite3'
        registry.rename(registry.with_suffix('.original'))
        registry.write_bytes(b'New registry at the same location')
        registry.chmod(0o600)
        raise SandboxComputerError('onboarding-not-found', 'Absent in replacement', 'Not original proof')
    lib.source_onboard = onboard
    with pytest.raises(ValueError, match='replaced'):
        worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert [call[2]['action'] for call in lib.calls] == ['status']


def test_setup_reports_real_plan_prerequisites_before_any_download(tmp_path):
    lib, request, plan, _ = source_library(tmp_path)
    plan['preset']['missing_prerequisites'] = ['read/write access to /dev/kvm', 'qemu-img']
    result = worker.execute_call(request, lib)
    assert result['source']['stage'] == 'blocked'
    assert result['source']['missingPrerequisites'] == plan['preset']['missing_prerequisites']
    assert [call[2]['action'] for call in lib.calls] == ['plan']


@pytest.mark.parametrize('stage', ['imported-unobserved', 'importing'])
def test_setup_recovery_reads_original_and_only_reconciles_a_pending_import(tmp_path, stage):
    lib, request, _, imported = source_library(tmp_path)
    original = lib.source_onboard
    def onboard(**kwargs):
        value = original(**kwargs)
        return {**value, 'stage': stage} if kwargs['action'] == 'status' else value
    lib.source_onboard = onboard
    result = worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert result['source']['baselineId'] == imported['baseline_id']
    assert [call[2]['action'] for call in lib.calls] == (['status', 'reconcile'] if stage == 'importing' else ['status'])


@pytest.mark.parametrize('failure', ['missing', 'ambiguous', 'changed-tools'])
def test_setup_recovery_never_reapplies_when_original_cannot_be_confirmed(tmp_path, failure):
    lib, request, _, _ = source_library(tmp_path)
    calls = []
    def onboard(**kwargs):
        calls.append(kwargs['action'])
        if failure == 'missing' or kwargs['action'] == 'reconcile':
            raise ValueError(failure)
        return {'stage': 'importing'}
    lib.source_onboard = onboard
    with pytest.raises(ValueError, match=failure):
        worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert calls == (['status'] if failure == 'missing' else ['status', 'reconcile'])


@pytest.mark.parametrize('field,value', [('operation_id', 'other'), ('baseline_name', 'other'),
    ('preset', 'other'), ('revision', True), ('stage', 'unlinked'), ('baseline_id', '')])
def test_setup_recovery_refuses_changed_or_uncommitted_source_identity(tmp_path, field, value):
    lib, request, _, imported = source_library(tmp_path)
    imported[field] = value
    with pytest.raises(RuntimeError, match='not confirmed'):
        worker.execute_call({**request, 'action': 'setup-recover'}, lib)
    assert [call[2]['action'] for call in lib.calls] == ['status']


@pytest.mark.parametrize('action', ['setup-prepare', 'setup-recover'])
def test_windows_setup_only_checks_native_capability(tmp_path, monkeypatch, action):
    from types import SimpleNamespace
    from amplifier_web import sandbox_native_desktop
    lib, request, _, _ = source_library(tmp_path)
    monkeypatch.setattr(worker, 'os', SimpleNamespace(name='nt'))
    calls = []
    monkeypatch.setattr(sandbox_native_desktop, 'execute', lambda payload, library: calls.append(payload) or {'ok': True})
    assert worker.execute_call({**request, 'action': action}, lib) == {'ok': True}
    assert calls[0]['action'] == 'setup-check' and not lib.calls


def test_start_read_reconcile_project_reach_channel_and_accelerator_and_preserve_across_lifecycle():
    lib = Library()
    lib.baselines = lambda **kwargs: [
        {'id': 'other', 'revision': 1, 'spec': {'reach_channel': False, 'accelerator': 'tcg'}},
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': True, 'accelerator': 'hvf'}},
    ]

    started = worker.execute_call(payload('start'), lib)
    assert started['sandbox']['reachChannel'] is True
    assert started['sandbox']['accelerator'] == 'hvf'

    # Subsequent execute/stop/remove preserve reachChannel and accelerator from prior binding.
    exec_req = {**payload('execute'), 'sandboxBinding': started['sandbox'], 'argv': ['/bin/echo', 'ok']}
    executed = worker.execute_call(exec_req, lib)
    assert executed['sandbox']['reachChannel'] is True
    assert executed['sandbox']['accelerator'] == 'hvf'

    # Read and reconcile re-project directly from baseline metadata (including recovery without prior binding).
    reconciled_no_prior = worker.execute_call(payload('reconcile'), lib)
    assert reconciled_no_prior['sandbox']['reachChannel'] is True
    assert reconciled_no_prior['sandbox']['accelerator'] == 'hvf'

    read_res = worker.execute_call({**payload('read'), 'sandboxBinding': started['sandbox']}, lib)
    assert read_res['sandbox']['reachChannel'] is True
    assert read_res['sandbox']['accelerator'] == 'hvf'

    stopped = worker.execute_call({**payload('stop'), 'sandboxBinding': started['sandbox']}, lib)
    assert stopped['sandbox']['reachChannel'] is True
    assert stopped['sandbox']['accelerator'] == 'hvf'


def test_missing_or_failing_baselines_defaults_reach_channel_false_and_accelerator_none():
    lib = Library()
    default_start = worker.execute_call(payload('start'), lib)
    assert default_start['sandbox']['reachChannel'] is False
    assert default_start['sandbox']['accelerator'] is None

    lib.baselines = lambda **kwargs: (_ for _ in ()).throw(RuntimeError('baselines unavailable'))
    failing_start = worker.execute_call(payload('start'), lib)
    assert failing_start['ok'] is True
    assert failing_start['sandbox']['reachChannel'] is False
    assert failing_start['sandbox']['accelerator'] is None

    lib.baselines = lambda **kwargs: [{'id': 'ubuntu', 'revision': 2, 'spec': {}}]
    empty_spec = worker.execute_call(payload('start'), lib)
    assert empty_spec['sandbox']['reachChannel'] is False
    assert empty_spec['sandbox']['accelerator'] is None


def test_setup_check_projects_reach_preview_network_proxy_and_provisioned_capabilities(tmp_path):
    lib, candidate, baseline = setup_library(tmp_path)
    seed_only_baseline = {
        'id': 'ubuntu-reach-dtu-seed', 'revision': 1,
        'spec': {
            'fidelity': 'prepared', 'reach_channel': True, 'preview_channel': True,
            'network_proxy': True, 'answer_iso': '/private/seed.iso',
        },
        'provenance': {'preset': 'ubuntu-reach-dtu'},
        'retired': False, 'purged': False, 'quarantine': None,
    }
    seed_with_stack_baseline = {
        'id': 'ubuntu-reach-dtu-seed-stack', 'revision': 1,
        'spec': {
            'fidelity': 'prepared', 'reach_channel': True, 'preview_channel': True,
            'network_proxy': True, 'answer_iso': '/private/seed.iso',
        },
        'provenance': {'provisioned_stack': 'reach-chromium-docker-dtu'},
        'retired': False, 'purged': False, 'quarantine': None,
    }
    provisioned_baseline = {
        'id': 'ubuntu-reach-dtu', 'revision': 1,
        'spec': {
            'fidelity': 'prepared', 'reach_channel': True, 'preview_channel': True,
            'network_proxy': True, 'answer_iso': None,
        },
        'provenance': {'provisioned_stack': 'reach-chromium-docker-dtu'},
        'retired': False, 'purged': False, 'quarantine': None,
    }
    seed_only_candidate = {
        **candidate, 'id': 'ubuntu-reach-dtu-seed-r1',
        'baseline': {'id': 'ubuntu-reach-dtu-seed', 'revision': 1, 'fidelity': 'prepared'},
    }
    seed_with_stack_candidate = {
        **candidate, 'id': 'ubuntu-reach-dtu-seed-stack-r1',
        'baseline': {'id': 'ubuntu-reach-dtu-seed-stack', 'revision': 1, 'fidelity': 'prepared'},
    }
    provisioned_candidate = {
        **candidate, 'id': 'ubuntu-reach-dtu-r1',
        'baseline': {'id': 'ubuntu-reach-dtu', 'revision': 1, 'fidelity': 'prepared'},
    }
    lib.inventory = lambda **kwargs: {
        'candidates': [candidate, seed_only_candidate, seed_with_stack_candidate, provisioned_candidate],
    }
    lib.baselines = lambda **kwargs: [
        baseline, seed_only_baseline, seed_with_stack_baseline, provisioned_baseline,
    ]

    result = worker.execute_call({'action': 'setup-check', 'sandboxPackage': worker.included_contract()}, lib)
    assert result['ok'] is True
    by_id = {item['id']: item for item in result['choices']}
    assert by_id['ubuntu-r2']['reachChannel'] is False
    assert by_id['ubuntu-r2']['previewChannel'] is False
    assert by_id['ubuntu-r2']['networkProxy'] is False
    assert by_id['ubuntu-r2']['provisioned'] is False
    assert by_id['ubuntu-reach-dtu-seed-r1']['reachChannel'] is True
    assert by_id['ubuntu-reach-dtu-seed-r1']['previewChannel'] is True
    assert by_id['ubuntu-reach-dtu-seed-r1']['networkProxy'] is True
    assert by_id['ubuntu-reach-dtu-seed-r1']['provisioned'] is False
    assert by_id['ubuntu-reach-dtu-seed-stack-r1']['provisioned'] is False
    assert by_id['ubuntu-reach-dtu-r1']['reachChannel'] is True
    assert by_id['ubuntu-reach-dtu-r1']['previewChannel'] is True
    assert by_id['ubuntu-reach-dtu-r1']['networkProxy'] is True
    assert by_id['ubuntu-reach-dtu-r1']['provisioned'] is True


@pytest.mark.parametrize('initial_stage,expected_actions', [
    ('baking', ['status', 'reconcile', 'apply']),
    ('abandoned', ['status', 'apply']),
])
def test_setup_recovery_reconciles_baking_and_retries_apply_on_abandoned(
    tmp_path, initial_stage, expected_actions,
):
    lib, request, _, imported = source_library(tmp_path)
    imported['preset'] = 'ubuntu-reach-dtu'
    reach_request = {**request, 'action': 'setup-recover', 'preset': 'ubuntu-reach-dtu'}

    def onboard(**kwargs):
        action = kwargs['action']
        lib.calls.append(('source', (), kwargs))
        if action == 'status':
            return {**imported, 'stage': initial_stage}
        if action == 'reconcile':
            return {**imported, 'stage': 'abandoned'}
        assert action == 'apply'
        return deepcopy(imported)

    lib.source_onboard = onboard
    result = worker.execute_call(reach_request, lib)
    assert [call[2]['action'] for call in lib.calls] == expected_actions
    assert result['source']['stage'] == 'imported-unobserved'
    assert result['source']['preset'] == 'ubuntu-reach-dtu'


def test_setup_recovery_never_reapplies_when_reconcile_remains_baking(tmp_path):
    lib, request, _, imported = source_library(tmp_path)
    imported['preset'] = 'ubuntu-reach-dtu'
    reach_request = {**request, 'action': 'setup-recover', 'preset': 'ubuntu-reach-dtu'}

    def onboard(**kwargs):
        action = kwargs['action']
        lib.calls.append(('source', (), kwargs))
        if action in {'status', 'reconcile'}:
            return {**imported, 'stage': 'baking'}
        pytest.fail(f'Unexpected {action} when reconcile remained baking')

    lib.source_onboard = onboard
    with pytest.raises(RuntimeError, match='not confirmed'):
        worker.execute_call(reach_request, lib)
    assert [call[2]['action'] for call in lib.calls] == ['status', 'reconcile']


def test_setup_recovery_maps_known_error_codes_to_controlled_messages_and_hides_raw_text(
    tmp_path, monkeypatch, capsys,
):
    import io
    import json
    from types import SimpleNamespace

    from sandbox_computer.schemas import SandboxComputerError

    lib, request, _, imported = source_library(tmp_path)
    imported['preset'] = 'ubuntu-reach-dtu'

    # 1. bake-cleanup-unresolved during reconcile stops without calling apply and emits only controlled errorCode+error.
    def unresolved_reconcile(**kwargs):
        lib.calls.append(('source', (), kwargs))
        if kwargs['action'] == 'status':
            return {**imported, 'stage': 'baking'}
        raise SandboxComputerError(
            'bake-cleanup-unresolved',
            '\x1b[31mRAW_STDERR /private/secret-bake-123\x1b[0m',
            'RAW_REMEDY_LEAK',
        )

    lib.source_onboard = unresolved_reconcile
    recover_req = {**request, 'action': 'setup-recover', 'preset': 'ubuntu-reach-dtu'}
    with pytest.raises(SandboxComputerError) as exc_info:
        worker.execute_call(recover_req, lib)
    assert exc_info.value.code == 'bake-cleanup-unresolved'
    assert [call[2]['action'] for call in lib.calls] == ['status', 'reconcile']

    lib.calls.clear()
    monkeypatch.setattr(worker.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(recover_req).encode())))
    monkeypatch.setattr('sandbox_computer.lib.source_onboard', unresolved_reconcile)
    worker.main()
    parsed = json.loads(capsys.readouterr().out)
    assert parsed == {
        'ok': False,
        'errorCode': 'bake-cleanup-unresolved',
        'error': worker._SETUP_ERROR_MESSAGES['bake-cleanup-unresolved'],
    }
    assert 'RAW_STDERR' not in parsed['error']
    assert 'RAW_REMEDY_LEAK' not in parsed['error']
    assert '/private/secret-bake-123' not in parsed['error']
    assert '\x1b' not in parsed['error']

    # 2. reach-dtu-bake-failed during setup-prepare emits only controlled errorCode+error without raw stderr/secrets.
    def failed_bake(**kwargs):
        if kwargs['action'] == 'plan':
            return {'action': 'plan', 'eligible_declarations': True,
                    'preset': {'preset': 'ubuntu-reach-dtu', 'missing_prerequisites': []}}
        raise SandboxComputerError(
            'reach-dtu-bake-failed',
            '\x1b[31mPlaywright stderr TOKEN=supersecret\x1b[0m',
            'Inspect /tmp/private-guest.log',
        )

    prepare_req = {**request, 'action': 'setup-prepare', 'preset': 'ubuntu-reach-dtu'}
    monkeypatch.setattr(worker.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(prepare_req).encode())))
    monkeypatch.setattr('sandbox_computer.lib.source_onboard', failed_bake)
    worker.main()
    parsed_prepare = json.loads(capsys.readouterr().out)
    assert parsed_prepare == {
        'ok': False,
        'errorCode': 'reach-dtu-bake-failed',
        'error': worker._SETUP_ERROR_MESSAGES['reach-dtu-bake-failed'],
    }
    assert 'supersecret' not in parsed_prepare['error']
    assert '/tmp/private-guest.log' not in parsed_prepare['error']
    assert '\x1b' not in parsed_prepare['error']

    # 3. Unrecognized SandboxComputerError codes during setup fall back to opaque sandbox_result_unconfirmed.
    def unknown_code_failure(**kwargs):
        raise SandboxComputerError(
            'unrecognized-internal-code',
            'secret guest stderr /private/leak',
            'secret remedy',
        )

    for setup_req in (prepare_req, recover_req):
        monkeypatch.setattr(worker.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(setup_req).encode())))
        monkeypatch.setattr('sandbox_computer.lib.source_onboard', unknown_code_failure)
        worker.main()
        parsed_unknown = json.loads(capsys.readouterr().out)
        assert parsed_unknown['ok'] is False
        assert parsed_unknown['status'] == 'unknown'
        assert parsed_unknown['code'] == 'sandbox_result_unconfirmed'
        assert 'errorCode' not in parsed_unknown
        assert 'secret guest stderr' not in parsed_unknown['message']
        assert '/private/leak' not in parsed_unknown['message']

    # 4. Non-setup actions keep fixed opaque sandbox_result_unconfirmed even for a known setup code.
    monkeypatch.setattr(worker.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(json.dumps(payload('start')).encode())))
    monkeypatch.setattr(
        'sandbox_computer.lib.acquire',
        lambda *a, **kw: (_ for _ in ()).throw(SandboxComputerError('bake-cleanup-unresolved', '/private/path leak', 'remedy')),
    )
    monkeypatch.setattr('sandbox_computer.lib.version', lambda: '0.21.0')
    worker.main()
    parsed_other = json.loads(capsys.readouterr().out)
    assert parsed_other['code'] == 'sandbox_result_unconfirmed'
    assert 'errorCode' not in parsed_other
    assert '/private/path' not in parsed_other['message']


def test_setup_prepare_and_recover_support_ubuntu_reach_dtu_preset_and_reject_unknown(tmp_path):
    lib, request, plan, imported = source_library(tmp_path)
    plan['preset']['preset'] = 'ubuntu-reach-dtu'
    imported['preset'] = 'ubuntu-reach-dtu'
    reach_request = {**request, 'preset': 'ubuntu-reach-dtu'}

    prepared = worker.execute_call(reach_request, lib)
    assert [call[2]['action'] for call in lib.calls] == ['plan', 'apply']
    assert all(call[2]['preset'] == 'ubuntu-reach-dtu' for call in lib.calls)
    assert prepared == {'ok': True, 'stateRoot': request['stateRoot'], 'source': {
        'preset': 'ubuntu-reach-dtu', 'stage': 'imported-unobserved',
        'baselineId': 'protected-ubuntu', 'baselineRevision': 1}}

    lib.calls.clear()
    recovered = worker.execute_call({**reach_request, 'action': 'setup-recover'}, lib)
    assert [call[2]['action'] for call in lib.calls] == ['status']
    assert lib.calls[0][2]['preset'] == 'ubuntu-reach-dtu'
    assert recovered['source']['preset'] == 'ubuntu-reach-dtu'

    # Plan preset mismatch fails closed without calling apply.
    lib.calls.clear()
    plan['preset']['preset'] = 'ubuntu-command'
    with pytest.raises(ValueError, match='setup plan'):
        worker.execute_call(reach_request, lib)
    assert [call[2]['action'] for call in lib.calls] == ['plan']

    # Unknown or invalid presets fail closed across all setup actions before touching lib.
    for action in ('setup-check', 'setup-prepare', 'setup-recover'):
        for bad_preset in ('', 'ubuntu-unknown', 123, False):
            lib.calls.clear()
            with pytest.raises(ValueError, match='supported Ubuntu setup preset'):
                worker.execute_call({**request, 'action': action, 'preset': bad_preset}, lib)
            assert not lib.calls


def _pending_stop_library(settled_state='stopped', *, recover_error=None, keep_pending=False):
    lib = Library()
    lib.value.update(state='stopped', pending_action='stop')

    def recover(identity, owner, generation=None, resolution='observe', state_root=None):
        lib.calls.append(('recover', (identity, owner), {
            'generation': generation, 'resolution': resolution, 'state_root': state_root,
        }))
        if recover_error is not None:
            raise recover_error
        if not keep_pending:
            lib.value.update(
                generation=lib.value['generation'] + 1,
                state=settled_state,
                pending_action=None,
            )
        return {'instance': deepcopy(lib.value)}

    lib.recover = recover
    return lib


def test_reconcile_auto_reconciles_pending_stop_when_vm_has_exited():
    lib = _pending_stop_library('stopped')
    result = worker.execute_call(owned(lib, 'reconcile'), lib)
    assert result['ok'] is True
    assert result['status'] == 'stopped'
    assert result['sandbox']['generation'] == 3
    assert result['sandbox']['pending_action'] is None
    assert [call[0] for call in lib.calls] == ['inspect', 'recover', 'inspect']
    assert lib.calls[1] == ('recover', ('sb-original', 'owner-one'), {
        'generation': 2, 'resolution': 'reconcile', 'state_root': worker.Path('/private/sandbox'),
    })


def test_stop_auto_reconciles_pending_stop_to_idempotent_stopped_or_retries_when_running():
    stopped_lib = _pending_stop_library('stopped')
    stopped = worker.execute_call(owned(stopped_lib, 'stop'), stopped_lib)
    assert stopped['ok'] is True
    assert stopped['status'] == 'stopped'
    assert stopped['sandbox']['generation'] == 3
    assert stopped['sandbox']['pending_action'] is None
    assert [call[0] for call in stopped_lib.calls] == ['inspect', 'recover', 'inspect']

    running_lib = _pending_stop_library('running')
    running_lib.value['state'] = 'running'
    retried = worker.execute_call(owned(running_lib, 'stop'), running_lib)
    assert retried['ok'] is True
    assert retried['status'] == 'stopped'
    assert retried['sandbox']['generation'] == 4
    assert [call[0] for call in running_lib.calls] == ['inspect', 'recover', 'inspect', 'lifecycle']
    assert running_lib.calls[-1] == ('lifecycle', ('sb-original', 'stop', 'owner-one'), {
        'generation': 3, 'force': False, 'state_root': worker.Path('/private/sandbox'),
    })


def test_remove_auto_reconciles_pending_stop_and_destroys_only_when_stopped():
    stopped_lib = _pending_stop_library('stopped')
    removed = worker.execute_call(owned(stopped_lib, 'remove'), stopped_lib)
    assert removed['ok'] is True
    assert removed['status'] == 'removed'
    assert removed['sandbox']['generation'] == 4
    assert [call[0] for call in stopped_lib.calls] == ['inspect', 'recover', 'inspect', 'lifecycle']
    assert stopped_lib.calls[-1] == ('lifecycle', ('sb-original', 'destroy', 'owner-one'), {
        'generation': 3, 'force': False, 'state_root': worker.Path('/private/sandbox'),
    })

    running_lib = _pending_stop_library('running')
    running_lib.value['state'] = 'running'
    refused = worker.execute_call(owned(running_lib, 'remove'), running_lib)
    assert refused['ok'] is False and refused['effectAdmitted'] is False
    assert refused['code'] == 'sandbox_not_stopped'
    assert [call[0] for call in running_lib.calls] == ['inspect', 'recover', 'inspect']


@pytest.mark.parametrize('mode', ['raises', 'still-pending'])
@pytest.mark.parametrize('action', ['reconcile', 'stop', 'remove'])
def test_pending_stop_fails_closed_when_recover_raises_or_remains_unsettled(mode, action):
    from sandbox_computer.schemas import SandboxComputerError

    err = SandboxComputerError('recovery-not-settled', 'Still running.', 'Wait.') if mode == 'raises' else None
    lib = _pending_stop_library('running', recover_error=err, keep_pending=mode == 'still-pending')
    lib.value['state'] = 'running'
    res = worker.execute_call(owned(lib, action), lib)
    assert res['ok'] is False
    if action == 'reconcile':
        assert res['sandbox']['pending_action'] == 'stop'
    else:
        assert res['effectAdmitted'] is False
        assert res['code'] == 'sandbox_operation_unsettled'
    assert [call[0] for call in lib.calls] == ['inspect', 'recover']


@pytest.mark.parametrize('pending', ['start', 'destroy', 'suspend', 'resume', 'capture'])
@pytest.mark.parametrize('action', ['reconcile', 'stop', 'remove'])
def test_non_stop_pending_actions_never_call_recover(pending, action):
    lib = _pending_stop_library('stopped')
    lib.value.update(state='stopped', pending_action=pending)
    res = worker.execute_call(owned(lib, action), lib)
    assert res['ok'] is False
    if action != 'reconcile':
        assert res['code'] == 'sandbox_operation_unsettled'
        assert res['effectAdmitted'] is False
    assert [call[0] for call in lib.calls] == ['inspect']


@pytest.mark.parametrize('action', ['read', 'execute'])
def test_read_and_execute_never_call_recover_on_pending_stop(action):
    lib = _pending_stop_library('stopped')
    req = owned(lib, action)
    if action == 'execute':
        req['argv'] = ['/bin/echo', 'ok']
    res = worker.execute_call(req, lib)
    assert res['ok'] is False
    if action == 'execute':
        assert res['code'] == 'sandbox_operation_unsettled'
        assert res['effectAdmitted'] is False
    else:
        assert res['sandbox']['pending_action'] == 'stop'
    assert [call[0] for call in lib.calls] == ['inspect']


def test_post_recover_identity_change_fails_closed_without_lifecycle():
    lib = _pending_stop_library('stopped')
    original_recover = lib.recover

    def tampered_recover(*args, **kwargs):
        out = original_recover(*args, **kwargs)
        lib.value['owner'] = 'different-owner'
        return out

    lib.recover = tampered_recover
    res = worker.execute_call(owned(lib, 'remove'), lib)
    assert res['ok'] is False and res['effectAdmitted'] is False
    assert res['code'] == 'sandbox_identity_changed'
    assert [call[0] for call in lib.calls] == ['inspect', 'recover', 'inspect']


@pytest.mark.parametrize('action,intervening_state', [
    ('stop', 'running'),
    ('remove', 'stopped'),
])
def test_post_recover_generation_advance_fails_closed_without_lifecycle(action, intervening_state):
    lib = _pending_stop_library('stopped')
    original_recover = lib.recover

    def racing_recover(*args, **kwargs):
        out = original_recover(*args, **kwargs)
        assert out['instance']['generation'] == 3
        lib.value.update(generation=4, state=intervening_state, pending_action=None)
        return out

    lib.recover = racing_recover
    res = worker.execute_call(owned(lib, action), lib)
    assert res['ok'] is False and res['effectAdmitted'] is False
    assert res['code'] == 'sandbox_identity_changed'
    assert [call[0] for call in lib.calls] == ['inspect', 'recover', 'inspect']


@pytest.mark.parametrize('bad_report', [None, {}, {'instance': 'not-a-dict'}])
def test_malformed_recover_report_fails_closed_without_lifecycle(bad_report):
    lib = _pending_stop_library('stopped')
    original_recover = lib.recover

    def broken_recover(*args, **kwargs):
        original_recover(*args, **kwargs)
        return bad_report

    lib.recover = broken_recover
    res = worker.execute_call(owned(lib, 'remove'), lib)
    assert res['ok'] is False and res['effectAdmitted'] is False
    assert res['code'] == 'sandbox_identity_changed'
    assert [call[0] for call in lib.calls] == ['inspect', 'recover']
