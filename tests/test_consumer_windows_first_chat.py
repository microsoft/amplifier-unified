"""Package-only worker failures must preserve evidence and settle owned effects."""
from contextlib import nullcontext
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def subject(tmp_path, monkeypatch):
    path = Path(__file__).parent / 'fixtures/consumer_windows_first_chat.py'
    spec = importlib.util.spec_from_file_location('worker_only_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    payload = tmp_path / 'payload'
    python = payload / 'python/python.exe'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'fixture, never executed')
    (python.parent / 'pythonw.exe').write_bytes(b'fixture, never executed')
    manifest = {'source': 'a' * 40, 'target': 'windows-x86_64', 'python': 'python/python.exe'}
    raw = json.dumps(manifest).encode()
    (payload / 'bundle.json').write_bytes(raw)
    output = tmp_path / 'first-chat'
    control = tmp_path / 'first-chat-control'
    calls, mode = [], {'value': 'success'}

    def save(path, value):
        path.write_text(json.dumps(value))

    def require_ci():
        if mode['value'] == 'not-hosted':
            raise AssertionError('hosted Windows required')

    helpers = SimpleNamespace(require_ci=require_ci, save=save,
                              token_user_default_owner=nullcontext)

    def firewall(action, group, programs=()):
        calls.append((action, group, list(programs)))
        if action == 'add':
            if mode['value'] == 'partial-firewall':
                raise RuntimeError('first rule created, second failed')
            return str(len(programs))
        if mode['value'] == 'cleanup':
            raise RuntimeError('rules remain')

    async def owned_command(argv, root, **options):
        calls.append(('worker', argv, options))
        assert helpers.evidence() == control
        save(control / 'ownership.json', {'root': str(root), 'jobsSettled': False})
        if mode['value'] == 'unsettled':
            raise RuntimeError('job close failed')
        save(control / 'ownership.json', {'root': str(root), 'jobsSettled': True})
        if mode['value'] == 'worker':
            raise RuntimeError('worker exited nonzero')
        if mode['value'] == 'timeout':
            raise TimeoutError('owned tree closed after deadline')
        output.mkdir()
        result = {'ok': True, 'externalNetworkBlocked': True, 'workersExited': True,
                  'payloadUnchanged': True, 'source': manifest['source']}
        if mode['value'] == 'partial-proof':
            result['workersExited'] = False
        if mode['value'] == 'wrong-source':
            result['source'] = 'b' * 40
        save(output / 'first-chat-result.json', result)

    helpers.owned_command = owned_command
    native = SimpleNamespace(firewall=firewall)
    monkeypatch.setattr(module, 'load', lambda name, filename: helpers if filename == 'manual_app_handoff_native.py' else native)
    monkeypatch.setattr(module.sys, 'executable', str(python))
    return SimpleNamespace(module=module, payload=payload, digest=hashlib.sha256(raw).hexdigest(),
                           output=output, control=control, calls=calls, mode=mode)


def test_success_runs_real_fixture_in_owned_job_and_removes_only_its_rule_group(subject):
    s = subject
    result = s.module.run(s.payload, s.digest, s.output)
    assert result['status'] == 'PASS'
    assert result['jobsSettled'] and result['rulesRemoved']
    assert result['installedAcceptance'] == 'not-run' and result['publicAcceptance'] is False
    add, worker, remove = s.calls
    assert add[0] == 'add' and remove == ('remove', add[1], [])
    assert add[1].startswith('AmplifierPackaged-') and len(add[2]) == 2
    assert worker[0] == 'worker' and worker[1][1:3] == ['-B', '-I']
    assert Path(worker[1][3]).name == 'consumer_first_chat.py'
    assert worker[1][-2:] == ['--windows-firewall-group', add[1]]
    assert worker[2]['timeout'] == 420
    assert json.loads((s.control / 'result.json').read_text()) == result


@pytest.mark.parametrize('mode', ['partial-firewall', 'worker', 'timeout', 'partial-proof', 'wrong-source'])
def test_failed_or_partial_worker_always_cleans_settled_rules_and_never_passes(subject, mode):
    s = subject; s.mode['value'] = mode
    with pytest.raises((RuntimeError, TimeoutError)):
        s.module.run(s.payload, s.digest, s.output)
    result = json.loads((s.control / 'result.json').read_text())
    assert result['status'] == 'FAIL' and result['rulesRemoved'] is True
    assert s.calls[-1] == ('remove', s.calls[0][1], [])
    if mode == 'partial-firewall':
        assert [call[0] for call in s.calls] == ['add', 'remove']


def test_unsettled_tree_keeps_network_containment_and_cannot_report_cleanup(subject):
    s = subject; s.mode['value'] = 'unsettled'
    with pytest.raises(RuntimeError, match='did not settle'):
        s.module.run(s.payload, s.digest, s.output)
    result = json.loads((s.control / 'result.json').read_text())
    assert result['status'] == 'FAIL' and result['rulesRemoved'] is False
    assert result['jobsSettled'] is False and 'cleanupErrorType' in result
    assert [call[0] for call in s.calls] == ['add', 'worker']


def test_cleanup_failure_cannot_turn_a_completed_worker_into_pass(subject):
    s = subject; s.mode['value'] = 'cleanup'
    with pytest.raises(RuntimeError, match='rules remain'):
        s.module.run(s.payload, s.digest, s.output)
    result = json.loads((s.control / 'result.json').read_text())
    assert result['firstChatPassed'] and result['jobsSettled']
    assert result['status'] == 'FAIL' and result['rulesRemoved'] is False


@pytest.mark.parametrize('refusal', ['not-hosted', 'wrong-hash', 'existing-output'])
def test_admission_refusal_makes_no_firewall_worker_or_evidence_changes(subject, refusal):
    s = subject
    digest = s.digest
    if refusal == 'not-hosted':
        s.mode['value'] = refusal
    elif refusal == 'wrong-hash':
        digest = '0' * 64
    else:
        s.output.mkdir()
        (s.output / 'original').write_text('retain')
    with pytest.raises((AssertionError, ValueError)):
        s.module.run(s.payload, digest, s.output)
    assert s.calls == [] and not s.control.exists()
    if refusal == 'existing-output':
        assert (s.output / 'original').read_text() == 'retain'
