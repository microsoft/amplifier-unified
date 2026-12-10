"""Native desktop identity and loss semantics, using the public tool boundary."""
from copy import deepcopy
from pathlib import Path

import pytest

from amplifier_web import sandbox_native_desktop as desktop
from amplifier_web import sandbox_environment_worker as worker


def payload(action='start'):
    return {'action': action, 'operationId': 'operation-one', 'sandboxOwner': 'owner-one',
            'sandboxPackage': worker.included_contract(),
            'sandbox': {'kind': 'windows-desktop', 'stateRoot': '/private/desktop',
                        'memoryMb': 4096, 'retention': 'destroy', 'network': 'none',
                        'profile': 'installer', 'name': 'Windows desktop', 'location': 'This computer'}}


class Library:
    def __init__(self):
        self.calls = []
        self.value = {'id': '84a2a0e9-3d8a-43d5-a612-6816c08cc96d', 'owner': 'owner-one',
                      'operation_id': 'operation-one', 'fingerprint': 'original-fingerprint',
                      'configuration': '<Configuration>exact-disabled-policy</Configuration>', 'state': 'present'}
        self.engine = {'name': 'windows-sandbox', 'installed': True, 'host_compatible': True,
                       'operations': ['native-start', 'native-inspect', 'native-connect', 'native-destroy']}

    def version(self):
        return '0.21.0'

    def windows_sandbox(self, action, **kwargs):
        self.calls.append((action, kwargs))
        if action == 'config':
            return {'configuration': '<Configuration>exact-disabled-policy</Configuration>'}
        if action == 'discover':
            return {'engine': deepcopy(self.engine), 'feature_state': 'not-established'}
        if action == 'destroy':
            self.value['state'] = 'destroyed'
        return deepcopy(self.value)


def owned(lib, action):
    first = worker.execute_call(payload(), lib)
    lib.calls.clear()
    return {**payload(action), 'sandboxBinding': first['sandbox']}


def test_disposable_create_open_discard_has_no_exec_generation_or_stop_claim():
    lib = Library()
    created = worker.execute_call(payload(), lib)
    assert created['status'] == 'running'
    assert created['readiness']['nativeSessionPresent'] is True
    assert created['readiness']['osReady'] is False
    assert 'generation' not in created['sandbox']
    opened = worker.execute_call({**payload('open'), 'sandboxBinding': created['sandbox']}, lib)
    removed = worker.execute_call({**payload('remove'), 'sandboxBinding': opened['sandbox']}, lib)
    assert removed['status'] == 'removed'
    assert [name for name, _ in lib.calls if name != 'config'] == ['start', 'inspect', 'connect', 'inspect', 'destroy']
    assert lib.calls[1][1] == {'memory_mb': 4096, 'owner': 'owner-one',
                             'operation_id': 'operation-one', 'state_root': Path('/private/desktop')}


@pytest.mark.parametrize('action', ['stop', 'execute', 'exportArtifacts'])
def test_unsupported_desktop_action_refuses_before_any_library_call(action):
    lib = Library()
    result = worker.execute_call(payload(action), lib)
    assert result['effectAdmitted'] is False
    assert lib.calls == []


@pytest.mark.parametrize('key,value', [('owner', 'someone-else'), ('operation_id', 'different'),
    ('id', 'c4320c37-bf63-4b77-823b-e9caf7ac8ba7'), ('fingerprint', 'different'),
    ('configuration', '<Configuration>shared-host-folder</Configuration>'),
    ('installer_io', {'inputs': ['a-private-file']})])
def test_changed_owner_session_or_input_policy_refuses_before_connect_or_destroy(key, value):
    lib = Library()
    request = owned(lib, 'remove')
    lib.value[key] = value
    with pytest.raises(ValueError):
        worker.execute_call(request, lib)
    assert [name for name, _ in lib.calls] == ['config', 'inspect']


def test_closed_desktop_cannot_resume_but_explicit_discard_remains_available():
    lib = Library()
    request = owned(lib, 'open')
    lib.value['state'] = 'absent'
    assert worker.execute_call(request, lib)['effectAdmitted'] is False
    assert all(name != 'connect' for name, _ in lib.calls)
    assert worker.execute_call({**request, 'action': 'remove'}, lib)['status'] == 'removed'


def test_lost_start_inspects_original_operation_without_deriving_uuid_or_restarting():
    lib = Library()
    observed = worker.execute_call(payload('reconcile'), lib)
    assert observed['sandbox']['id'] == lib.value['id']
    assert [name for name, _ in lib.calls] == ['config', 'inspect']
    assert lib.calls[-1][1] == {'owner': 'owner-one', 'operation_id': 'operation-one',
                              'state_root': Path('/private/desktop')}


def test_check_does_not_claim_feature_or_desktop_ready_or_create_session(tmp_path):
    lib = Library()
    result = desktop.setup_check({'stateRoot': str(tmp_path / 'private')}, lib)
    assert result['choices'][0]['available'] is True
    assert result['guestReady'] is False
    assert result['choices'][0]['settings']['retention'] == 'destroy'
    assert [name for name, _ in lib.calls] == ['discover']
    lib.engine['operations'] = ['config']
    result = desktop.setup_check({'stateRoot': str(tmp_path / 'private')}, lib)
    assert result['choices'][0]['available'] is False


def test_native_configuration_keeps_only_disposable_policy():
    from amplifier_web.sandbox_environments import settings
    selected = payload()['sandbox']
    assert settings(selected) == selected
    for key, value in [('retention', 'persistent'), ('network', 'internet-only'),
                       ('memoryMb', True), ('baselineId', 'linux')]:
        with pytest.raises(ValueError):
            settings({**selected, key: value})


def test_native_call_keeps_public_library_owner_without_an_outer_process(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from amplifier_web import sandbox_environments as provider
    lib = Library()
    state = tmp_path / 'desktop'
    state.mkdir(mode=0o700)
    request = payload()
    request['sandbox']['stateRoot'] = str(state)
    checked = []
    monkeypatch.setattr(provider, '_included', lambda value: checked.append(value))
    monkeypatch.setitem(sys.modules, 'sandbox_computer', SimpleNamespace(lib=lib))
    monkeypatch.setattr(provider.subprocess, 'Popen', lambda *a, **k: pytest.fail('Unexpected second process owner'))
    result = provider.native_call(request)
    assert result['status'] == 'running'
    assert checked == [worker.included_contract()]
    assert lib.calls[-1][1]['state_root'] == state
    assert not any('environment' in args for _, args in lib.calls)


def test_native_call_refuses_changed_private_directory_before_library_effect(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace
    from amplifier_web import sandbox_environments as provider
    lib = Library()
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    alias = tmp_path / 'alias'
    alias.symlink_to(private, target_is_directory=True)
    request = payload()
    request['sandbox']['stateRoot'] = str(alias)
    monkeypatch.setattr(provider, '_included', lambda value: None)
    monkeypatch.setitem(sys.modules, 'sandbox_computer', SimpleNamespace(lib=lib))
    assert provider.native_call(request)['effectAdmitted'] is False
    assert lib.calls == []
