"""A Windows acceptance result must prove the actual active program rule scope."""
import importlib.util
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location('consumer_windows_network', Path(__file__).parent / 'fixtures/consumer_windows_network.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def facts():
    return {'profiles': [{'enabled': True} for _ in range(3)], 'rules': [
        {'program': r'C:\Private\python.exe', 'enabled': 'True', 'direction': 'Outbound', 'action': 'Block',
         'profile': 'Any', 'remoteAddresses': sorted(fixture.RANGES)}]}


def test_acceptance_requires_active_matching_rule_for_every_payload_program():
    result = fixture.verify_rules(facts(), ['C:/Private/python.exe'])
    assert result['programs'] == 1
    with pytest.raises(RuntimeError, match='exact payload'):
        fixture.verify_rules(facts(), ['C:/Private/python.exe', 'C:/Private/pythonw.exe'])
    with pytest.raises(RuntimeError, match='exact payload'):
        fixture.verify_rules(facts(), ['C:/Another/python.exe'])


@pytest.mark.parametrize('field,value', [('enabled', 'False'), ('direction', 'Inbound'), ('action', 'Allow'),
                                         ('profile', 'Private'), ('remoteAddresses', ['Any'])])
def test_wrong_firewall_rule_never_counts_as_network_isolation(field, value):
    observed = facts();observed['rules'][0][field] = value
    with pytest.raises(RuntimeError, match='exact payload'):
        fixture.verify_rules(observed, ['C:/Private/python.exe'])


def test_disabled_firewall_profile_refuses_even_with_matching_rules():
    observed = facts();observed['profiles'][1]['enabled'] = False
    with pytest.raises(RuntimeError, match='not enabled'):
        fixture.verify_rules(observed, ['C:/Private/python.exe'])


def test_synthetic_startup_diagnostics_are_scoped_redacted_and_bounded(tmp_path, monkeypatch):
    module_spec = importlib.util.spec_from_file_location('consumer_fixture_diagnostics', Path(__file__).parent / 'fixtures/consumer_fixture_diagnostics.py')
    diagnostic = importlib.util.module_from_spec(module_spec);module_spec.loader.exec_module(diagnostic)
    folder = tmp_path / 'logs/workers';folder.mkdir(parents=True)
    name = 'startup-' + 'a' * 32 + '.log'
    (folder / name).write_text('x' * 70000 + '\napi_key="synthetic-secret"\nPermissionError: denied mount')
    (folder / ('startup-' + 'b' * 32 + '.log')).symlink_to(folder / name)
    events = [{'type': 'runtime.error', 'diagnosticReceipt': name},
              {'type': 'runtime.error', 'diagnosticReceipt': name},
              {'type': 'runtime.error', 'diagnosticReceipt': '../outside'},
              {'type': 'runtime.error', 'diagnosticReceipt': 'startup-' + 'b' * 32 + '.log'}]
    result = diagnostic.startup_diagnostics(tmp_path, events)
    assert len(result) == 1 and result[0]['receipt'] == name
    assert result[0]['truncated'] is True and len(result[0]['text']) <= 60000
    assert 'synthetic-secret' not in result[0]['text']
    assert 'PermissionError: denied mount' in result[0]['text']
