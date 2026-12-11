"""Portable fixture-contract checks; actual qualification is the Windows job."""
import ast
import asyncio
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import pytest


@pytest.fixture
def fixture_module():
    path = Path(__file__).parent / 'fixtures/manual_app_handoff_native.py'
    spec = importlib.util.spec_from_file_location('manual_fixture_contract', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_native_fixture_compiles_and_keeps_production_verifiers_real():
    path = Path(__file__).parent / 'fixtures/manual_app_handoff_native.py'
    source = path.read_text()
    ast.parse(source)
    assert 'WindowsOwnedProcess.start' in source and 'trusted_python=sys._base_executable' in source
    assert "artifacts._get = local_acquisition" in source
    for name in ('_native_binding', '_payload', '_health', '_pinned_reader', 'installed_target'):
        assert name + ' =' not in source
    assert "'publicAcceptance': False" in source
    assert "'UV_LINK_MODE': 'copy'" in source


def test_native_fixture_is_a_separate_narrow_workflow():
    path = Path(__file__).parents[1] / '.github/workflows/manual-app-handoff-native.yml'
    source = path.read_text()
    assert 'runs-on: windows-latest' in source and 'matrix:' not in source
    assert 'workflow_dispatch:' in source
    assert 'platform-mechanisms' not in source and 'release.yml' not in source
    assert "ref: ${{ github.event.pull_request.head.sha || github.sha }}" in source


@pytest.mark.parametrize('settled', [False, True])
def test_cleanup_preserves_child_checkpoint_and_requires_settlement(tmp_path, monkeypatch, fixture_module, settled):
    root = tmp_path / 'manual-handoff-fixture'
    root.mkdir()
    evidence = tmp_path / 'evidence'
    evidence.mkdir()
    (root / 'child.json').write_text('{"status":"FAIL","stage":"payload"}')
    (evidence / 'ownership.json').write_text(json.dumps({'root': str(root), 'jobsSettled': settled}))
    monkeypatch.setattr(fixture_module, 'evidence', lambda: evidence)
    monkeypatch.setattr(fixture_module, 'canonical_temp', lambda: tmp_path)
    assert fixture_module.cleanup() is settled
    assert root.exists() is not settled
    assert json.loads((evidence / 'child-progress.json').read_text())['stage'] == 'payload'
    assert json.loads((evidence / 'cleanup.json').read_text())['removed'] is settled


def test_outer_failure_retains_terminal_fact_and_partial_cases(tmp_path, monkeypatch, fixture_module):
    root, evidence = tmp_path / 'root', tmp_path / 'evidence'
    root.mkdir()
    (root / 'child.json').write_text('{"status":"FAIL","stage":"payload","checks":{"owner":"PASS"}}')
    monkeypatch.setenv('HANDOFF_ROOT', str(root))
    monkeypatch.setattr(fixture_module, 'evidence', lambda: evidence)
    async def timed_out():
        raise TimeoutError()
    monkeypatch.setattr(fixture_module, 'contained', timed_out)
    assert fixture_module.run() is False
    result = json.loads((evidence / 'native.json').read_text())
    assert result['checks'] == {'owner': 'PASS'}
    assert result['status'] == 'FAIL' and result['failure']['type'] == 'TimeoutError'


def test_preparation_uv_operations_use_owned_tree_not_raw_timeout(fixture_module):
    import inspect
    tree = ast.parse(inspect.getsource(fixture_module.prepare))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    assert sum(isinstance(node.func, ast.Name) and node.func.id == 'owned_command' for node in calls) == 2
    assert not any(isinstance(node.func, ast.Attribute) and node.func.attr == 'run'
                   and isinstance(node.func.value, ast.Name) and node.func.value.id == 'subprocess' for node in calls)
    assert 'jobsSettled' in inspect.getsource(fixture_module.owned_command)


def test_native_fixture_has_one_observation_deadline_not_nested_reconcile_timeout(fixture_module):
    import inspect
    flow = ast.parse(inspect.getsource(fixture_module.controlled_flow))
    assert not any(isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr in {'timeout', 'wait_for'} for node in ast.walk(flow))
    assert 'await asyncio.wait_for(job.wait(), 900)' in inspect.getsource(fixture_module.contained)
    assert "assert result['status'] == 'succeeded'" in inspect.getsource(fixture_module.controlled_flow)
    assert "assert await handoff.verify_current(manager, full=True)" in inspect.getsource(fixture_module.controlled_flow)


def test_pending_audits_uses_fixed_labels_not_task_names_locals_or_paths(fixture_module):
    async def run():
        secret = '/private/path/credential-canary'
        release = asyncio.Event()
        async def _payload():
            assert secret
            await release.wait()
        task = asyncio.create_task(_payload(), name=secret)
        try:
            await asyncio.sleep(0)
            facts = fixture_module.pending_audits()
            assert facts == ['_payload']
            assert secret not in json.dumps(facts)
        finally:
            release.set()
            await task
    asyncio.run(run())


def test_synthetic_diagnostics_keep_known_frames_without_private_prose(fixture_module):
    capture = fixture_module.CommandDiagnostics()
    raw = (b'private-key-canary\n' * 7000 +
           b'  File "C:\\private-key-canary\\tests\\fixtures\\consumer_windows_network.py", line 40, in prove\n'
           b'    request = "private-key-canary"\n'
           b'  File "C:\\private-key-canary.py", line 1, in private_key_canary\n'
           b'PermissionError: [WinError 5] private-key-canary\n')
    capture.feed(raw[:40000]); capture.feed(raw[40000:])
    result = capture.record()
    assert result['bytes'] == len(raw)
    assert result['sha256'] == hashlib.sha256(raw).hexdigest()
    assert result['truncated'] and result['examinedTailBytes'] == 65536
    assert result['retainedBytes'] == 0
    assert result['frames'] == [{'file': 'tests/fixtures/consumer_windows_network.py',
                                  'line': 40, 'function': 'prove'}]
    assert result['exceptions'] == [{'class': 'PermissionError', 'WinError': 5}]
    assert 'private-key-canary' not in json.dumps(result)


@pytest.mark.parametrize('diagnostics', [False, True])
def test_owned_child_failure_settles_and_diagnostics_are_opt_in(tmp_path, monkeypatch, fixture_module, diagnostics):
    evidence = tmp_path / 'evidence'; evidence.mkdir()
    (evidence / 'ownership.json').write_text('{"jobsSettled":true}')
    monkeypatch.setattr(fixture_module, 'evidence', lambda: evidence)
    closed = []

    async def exercise():
        stdout, stderr = asyncio.StreamReader(), asyncio.StreamReader()
        stdout.feed_data(b'private-output-canary\n'); stdout.feed_eof()
        stderr.feed_data(b'ValueError: private-output-canary\n'); stderr.feed_eof()
        async def wait():
            await asyncio.sleep(0)
        async def close():
            closed.append(True)
            return SimpleNamespace(active_processes=0, payload_returncode=1)
        job = SimpleNamespace(stdout=stdout, stderr=stderr, wait=wait, close=close,
                              tree_empty=True, io_finalized=True)
        async def start(*args, **kwargs):
            return job
        monkeypatch.setitem(sys.modules, 'amplifier_web.windows_jobs',
                            SimpleNamespace(WindowsOwnedProcess=SimpleNamespace(start=start)))
        with pytest.raises(AssertionError):
            await fixture_module.owned_command(['synthetic-fixture'], tmp_path,
                env={}, cwd=tmp_path, timeout=1, diagnostics=diagnostics)
    asyncio.run(exercise())
    record = json.loads((evidence / 'preparation-command.json').read_text())
    assert closed == [True] and record['settled'] and record['exitCode'] == 1
    assert ('diagnostics' in record) is diagnostics
    assert 'private-output-canary' not in json.dumps(record)
    if diagnostics:
        assert record['diagnostics']['stderr']['exceptions'] == [{'class': 'ValueError'}]
        assert record['diagnostics']['stdout']['bytes'] == len(b'private-output-canary\n')
