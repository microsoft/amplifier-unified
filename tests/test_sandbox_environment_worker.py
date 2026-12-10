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
