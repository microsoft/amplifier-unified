"""Later scan proof must not rewrite or misattribute the original build evidence."""
from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path

import pytest
import yaml

from test_windows_consumer_scan import FakeDefender, inputs, scans  # noqa: F401

spec = importlib.util.spec_from_file_location('windows_packaged_artifact_native',
    Path(__file__).parent / 'fixtures/windows_packaged_artifact_native.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


def qualification(inputs, tmp_path):
    producer, archive, original = inputs
    scan = scans.scan(*inputs, defender=FakeDefender())
    later = tmp_path / 'later-scan.json'
    later.write_bytes(original.read_bytes())
    original_value = deepcopy(scan)
    original_value.update(status='inconclusive', error='Observation unavailable before scan', assets=[])
    original.write_text(json.dumps(original_value))
    output = tmp_path / 'acceptance'; output.mkdir()
    return producer, archive, later, hashlib.sha256(later.read_bytes()).hexdigest(), '123456', output


def test_explicit_later_clean_receipt_qualifies_copy_and_keeps_original(inputs, tmp_path):
    args = qualification(inputs, tmp_path)
    before = {p.relative_to(inputs[0]).as_posix(): p.read_bytes() for p in inputs[0].rglob('*') if p.is_file()}
    copied, record = fixture.select_later_scan(*args)
    assert copied != inputs[0]
    assert record['originalStatus'] == 'inconclusive' and record['laterStatus'] == 'clean'
    assert record['runId'] == '123456'
    assert record['receiptSha256'] == args[3]
    assert (copied / scans.REPORT).read_bytes() == args[2].read_bytes()
    for name, data in before.items():
        assert (inputs[0] / name).read_bytes() == data
        if name != scans.REPORT:
            assert (copied / name).read_bytes() == data
    evidence = args[-1] / 'evidence'
    assert (evidence / 'original-windows-defender-scan.json').read_bytes() == before[scans.REPORT]
    assert (evidence / 'later-windows-defender-scan.json').read_bytes() == args[2].read_bytes()
    assert json.loads((evidence / 'later-scan-selection.json').read_bytes()) == record
    with pytest.raises(ValueError, match='previous verification'):
        fixture.select_later_scan(*args)


@pytest.mark.parametrize('fault', ['digest', 'run', 'status', 'source', 'compiler', 'setup', 'archive',
                                   'original-detected', 'asset-detected', 'asset-detected-or-error',
                                   'asset-exit-error', 'receipt-link', 'producer-link'])
def test_missing_unqualified_changed_or_detected_proof_cannot_admit_installation(inputs, tmp_path, fault):
    args = list(qualification(inputs, tmp_path))
    if fault == 'digest': args[3] = 'e' * 64
    elif fault == 'run': args[4] = ''
    elif fault in {'status', 'source', 'compiler'}:
        value = json.loads(args[2].read_bytes())
        if fault == 'status': value['status'] = 'inconclusive'
        elif fault == 'source': value['source'] = 'e' * 40
        else: value['compiler']['sha256'] = 'e' * 64
        args[2].write_text(json.dumps(value)); args[3] = hashlib.sha256(args[2].read_bytes()).hexdigest()
    elif fault == 'setup':
        next(inputs[0].glob('AmplifierUnifiedSetup-*.exe')).write_bytes(b'changed setup')
    elif fault == 'archive': args[1].write_bytes(b'changed archive')
    elif fault in {'original-detected', 'asset-detected', 'asset-detected-or-error', 'asset-exit-error'}:
        value = json.loads(inputs[2].read_bytes())
        if fault == 'original-detected': value['status'] = 'detected'
        elif fault == 'asset-exit-error': value['assets'] = [{'status': 'inconclusive', 'exitCode': 2}]
        else: value['assets'] = [{'status': fault.removeprefix('asset-')}]
        inputs[2].write_text(json.dumps(value))
    elif fault == 'receipt-link':
        link = tmp_path / 'receipt-link'; link.symlink_to(args[2]); args[2] = link
    else:
        link = inputs[0] / 'linked-command'; link.symlink_to(inputs[0] / 'amplifier-unified.exe')
    before = inputs[2].read_bytes()
    with pytest.raises((ValueError, KeyError)):
        fixture.select_later_scan(*args)
    assert inputs[2].read_bytes() == before
    assert not (args[-1] / 'later-scan-verified-producer').exists()


def test_later_scan_workflow_uses_explicit_download_and_never_scan_replay():
    path = Path(__file__).parents[1] / '.github/workflows/consumer-windows-acceptance.yml'
    workflow = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    steps = workflow['jobs']['native']['steps']
    later = next(row for row in steps if row.get('with', {}).get('run-id') == '${{ inputs.later_scan_run_id }}')
    assert later['with']['name'] == 'windows-host-acceptance'
    validation = next(row for row in steps if row.get('name') == 'Validate explicit later-scan selection')
    assert steps.index(validation) < steps.index(later)
    assert "SCAN_ONLY -eq 'true'" in validation['run'] and "REFRESH -eq 'true'" in validation['run']
    install = next(row for row in steps if row.get('name') == 'Verify unchanged input and exercise installed native owner')
    assert '--later-scan-receipt' in install['run'] and '--later-scan-sha256' in install['run']
    assert install['if'] == 'inputs.scan_only != true && inputs.refresh_definitions != true'
    scan = next(row for row in steps if row.get('name') == 'Scan unchanged artifacts without installing or changing protection')
    assert scan['if'] == 'inputs.scan_only == true'


def baseline_fixture(inputs, tmp_path):
    producer, archive, later, digest, run_id, _ = qualification(inputs, tmp_path)
    artifact = tmp_path / 'baseline'
    (artifact / 'archive').mkdir(parents=True)
    producer.rename(artifact / 'windows-setup')
    archive.rename(artifact / 'archive' / archive.name)
    plan = {'kind': 'windows-consumer-packaged', 'version': '1.2.3', 'source': 'a' * 40,
            'delivery': {'sha256': scans.identity(artifact / 'archive' / archive.name)['sha256'],
                         'manifestSha256': 'f' * 64}}
    (artifact / 'windows-setup/windows-consumer-plan.json').write_text(json.dumps(plan))
    source = tmp_path / 'retained-source'; source.mkdir()
    return artifact, source, tmp_path / 'baseline-verification', later, digest, run_id


def test_prior_source_and_later_scan_stay_bound_independently_from_candidate(inputs, tmp_path, monkeypatch):
    import package_consumer_desktop as desktop
    artifact, source, output, later, digest, run = baseline_fixture(inputs, tmp_path)
    original = (artifact / 'windows-setup' / scans.REPORT).read_bytes()
    calls = []
    def verify(producer, archive, plan, archive_hash, manifest_hash, selected_source, *, current_verifier):
        assert selected_source == source and current_verifier is True
        assert plan['source'] == 'a' * 40 and plan['version'] == '1.2.3'
        assert archive.parent == artifact / 'archive'
        assert scans.identity(archive)['sha256'] == archive_hash
        assert manifest_hash == 'f' * 64
        calls.append(scans.verify(producer, archive, producer / scans.REPORT))
    monkeypatch.setattr(desktop, 'verify_windows_setup', verify)
    producer, plan, scan = fixture.qualify_baseline(artifact, source, output,
        later_receipt=later, later_sha256=digest, later_run_id=run)
    assert len(calls) == 1 and producer != artifact / 'windows-setup'
    assert scan['originalStatus'] == 'inconclusive' and scan['laterStatus'] == 'clean'
    assert (artifact / 'windows-setup' / scans.REPORT).read_bytes() == original
    receipt = json.loads((output / 'evidence/baseline-selection.json').read_bytes())
    assert receipt['source'] == plan['source'] and receipt['laterScanQualification'] == scan


@pytest.mark.parametrize('fault', ['missing-source', 'missing-receipt', 'wrong-hash', 'wrong-source'])
def test_baseline_refusal_happens_before_any_subject_launch(inputs, tmp_path, monkeypatch, fault):
    import package_consumer_desktop as desktop
    artifact, source, output, later, digest, run = baseline_fixture(inputs, tmp_path)
    if fault == 'missing-source': source = None
    elif fault == 'missing-receipt': later = None
    elif fault == 'wrong-hash': digest = '0' * 64
    else:
        plan_path = artifact / 'windows-setup/windows-consumer-plan.json'
        plan = json.loads(plan_path.read_bytes()); plan['source'] = '../not-a-revision'
        plan_path.write_text(json.dumps(plan))
    monkeypatch.setattr(desktop, 'verify_windows_setup', lambda *a, **kw: pytest.fail('Invalid baseline reached verifier'))
    with pytest.raises(ValueError):
        fixture.qualify_baseline(artifact, source, output, later_receipt=later,
                                 later_sha256=digest, later_run_id=run)


def test_baseline_workflow_retains_separate_source_scan_and_diagnostics():
    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/consumer-windows-acceptance.yml').read_text(), Loader=yaml.BaseLoader)
    assert len(workflow['on']['workflow_dispatch']['inputs']) <= 10
    steps = workflow['jobs']['native']['steps']
    checkout = next(row for row in steps if row.get('with', {}).get('path') == 'retained-baseline-producer')
    assert checkout['with']['ref'] == '${{ steps.baseline.outputs.source }}'
    scan = next(row for row in steps if row.get('with', {}).get('run-id') == '${{ inputs.baseline_scan_run_id }}')
    assert scan['with']['path'] == '${{ runner.temp }}/selected-baseline-scan'
    install = next(row for row in steps if row.get('name') == 'Verify unchanged input and exercise installed native owner')
    for argument in ('--baseline-producer-source', '--baseline-later-scan-receipt', '--baseline-later-scan-sha256', '--baseline-later-scan-run-id'):
        assert argument in install['run']
    assert "if ($env:BASELINE_RUN_ID)" in install['run'] and "'--automatic-refresh'" in install['run']
    assert steps.index(checkout) < steps.index(install) and steps.index(scan) < steps.index(install)
    assert any('host-acceptance/baseline-verification/evidence' in row.get('with', {}).get('path', '') for row in steps)


def test_host_candidate_baseline_uses_existing_later_scan_owner(tmp_path, monkeypatch):
    """The producer composes original baseline proof before launching its subject."""
    import re
    import sys
    from types import SimpleNamespace

    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text(),
                         Loader=yaml.BaseLoader)
    fields = ('windows_baseline_scan_run_id', 'windows_baseline_scan_receipt_sha256')
    assert len(workflow['on']['workflow_dispatch']['inputs']) <= 10
    for trigger in ('workflow_dispatch', 'workflow_call'):
        for field in fields:
            assert workflow['on'][trigger]['inputs'][field]['type'] == 'string'
    steps = next(job['steps'] for job in workflow['jobs'].values()
                 if any(step.get('name') == 'Exercise native Windows installation and owned scheduled host'
                        for step in job.get('steps', [])))
    validation = next(step for step in steps if step.get('name') == 'Validate explicit later baseline scan selection')
    scan = next(step for step in steps if step.get('with', {}).get('run-id') == '${{ inputs.windows_baseline_scan_run_id }}')
    baseline = next(step for step in steps if step.get('with', {}).get('run-id') == '${{ inputs.windows_baseline_run_id }}')
    assert steps.index(validation) < min(steps.index(scan), steps.index(baseline))
    assert '$env:BASELINE_SCAN_RUN -or $env:BASELINE_SCAN_SHA256' in validation['run']
    for field in ('BASELINE_RUN_ID', 'BASELINE_SCAN_RUN', 'BASELINE_SCAN_SHA256'):
        assert f'$env:{field} -cnotmatch' in validation['run']
    assert scan['with']['name'] == 'windows-host-acceptance'
    assert scan['with']['path'] == '${{ runner.temp }}/selected-baseline-scan'
    checkout = next(step for step in steps if step.get('with', {}).get('path') == 'retained-baseline-producer')
    assert checkout['with']['ref'] == '${{ steps.baseline.outputs.source }}'
    install = next(step for step in steps if step.get('name') == 'Exercise native Windows installation and owned scheduled host')
    assert steps.index(checkout) < steps.index(install) and steps.index(scan) < steps.index(install)
    for field, environment in zip(fields, ('BASELINE_SCAN_RUN', 'BASELINE_SCAN_SHA256')):
        assert install['env'][environment] == '${{ inputs.' + field + ' }}'
    code = re.search(r"@'\n(.*?)\n\s*'@\s*\|", install['run'], re.S).group(1)
    calls = []
    def qualify(*args, **kwargs):
        calls.append((args, kwargs))
        return args[2] / 'later-scan-verified-producer', {}, {'laterStatus': 'clean'}
    monkeypatch.setitem(sys.modules, 'windows_packaged_artifact_native', SimpleNamespace(qualify_baseline=qualify))
    monkeypatch.setattr(sys, 'path', list(sys.path))
    workspace, temporary = tmp_path / 'source', tmp_path / 'runner'
    monkeypatch.setenv('GITHUB_WORKSPACE', str(workspace))
    monkeypatch.setenv('RUNNER_TEMP', str(temporary))
    monkeypatch.setenv('BASELINE_SCAN_RUN', '123456')
    monkeypatch.setenv('BASELINE_SCAN_SHA256', 'd' * 64)
    exec(compile(code, '<producer baseline selection>', 'exec'), {})
    assert calls == [((temporary / 'windows-baseline', workspace / 'retained-baseline-producer',
                      temporary / 'native-consumer/baseline-verification'), {
                          'later_receipt': temporary / 'selected-baseline-scan/evidence/windows-defender-scan.json',
                          'later_sha256': 'd' * 64, 'later_run_id': '123456'})]
    # Only the explicit later-scan branch forwards the composed producer and
    # current verifier; the original artifact/source remain separate inputs.
    branch = install['run'].split('if ($env:BASELINE_SCAN_RUN) {', 1)[1].split(
        '& $controller -B -I tests/fixtures/windows_packaged_host_native.py', 1)[0]
    assert 'if ($LASTEXITCODE -ne 0)' in branch
    assert "'--baseline-producer'" in branch and "'--baseline-current-verifier'" in branch
    assert install['run'].count("'--baseline-current-verifier'") == 1
    assert 'baseline-verification/later-scan-verified-producer' in branch
    assert any('native-consumer/baseline-verification/evidence' in step.get('with', {}).get('path', '')
               for step in steps)


@pytest.mark.parametrize('outcome', ['success', 'key-error', 'cancelled', 'diagnostic-write-failed'])
def test_installed_refresh_diagnostics_preserve_original_outcome_and_restore_owner(tmp_path, outcome):
    import asyncio
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location('windows_packaged_update_native',
        Path(__file__).parent / 'fixtures/windows_packaged_update_native.py')
    subject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subject)
    calls = []
    error = asyncio.CancelledError() if outcome == 'cancelled' else KeyError('original-receipt-key')
    async def original(*args):
        calls.append(args)
        if outcome != 'success':
            raise error
        return 'original-result'
    owner = SimpleNamespace(__file__=__file__, _refresh_payload=original)
    def save(path, value):
        if outcome == 'diagnostic-write-failed':
            raise OSError('diagnostic destination unavailable')
        path.write_text(json.dumps(value))
    arguments = (SimpleNamespace(launcher=tmp_path / 'host/python'), tmp_path / 'app', {},
                 tmp_path / 'previous', tmp_path, {'consumer-install.json': b'private fixture'},
                 None, None, {'step': "updating setup's records"})
    with subject.observe_payload_refresh(owner, tmp_path, SimpleNamespace(save=save)):
        if outcome == 'success':
            assert asyncio.run(owner._refresh_payload(*arguments)) == 'original-result'
        else:
            with pytest.raises(type(error)) as caught:
                asyncio.run(owner._refresh_payload(*arguments))
            assert caught.value is error
    assert owner._refresh_payload is original and calls == [arguments]
    if outcome != 'diagnostic-write-failed':
        record = json.loads((tmp_path / 'payload-refresh-diagnostics-1.json').read_text())[0]
        assert record['receiptKeys'] == ['consumer-install.json']
        assert record['receiptBytes'] == {'consumer-install.json': len(b'private fixture')}
        assert 'private fixture' not in json.dumps(record)
        assert record['ownerSha256'] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
        if outcome != 'success':
            assert record['errorType'] == type(error).__name__
            assert len(record['traceback']) <= 12000


@pytest.mark.parametrize('outcome', ['success', 'stop-refused', 'cancelled', 'diagnostic-write-failed', 'snapshot-failed'])
def test_task_observation_does_not_retry_or_replace_native_outcomes(tmp_path, outcome):
    import asyncio
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location('observed_packaged_update_native',
        Path(__file__).parent / 'fixtures/windows_packaged_update_native.py')
    subject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subject)
    calls, snapshots = [], []
    error = asyncio.CancelledError() if outcome == 'cancelled' else RuntimeError('Original owner refusal')
    def start():
        calls.append('start')
        return 'started'
    def stop():
        calls.append('stop')
        if outcome != 'success':
            raise error
        return 'stopped'
    def snapshot(service, *, scheduler):
        snapshots.append(scheduler)
        if outcome == 'snapshot-failed':
            raise OSError('Read-only evidence unavailable')
        return {'oldRun': 'retained', 'scheduler': scheduler}
    def save(path, value):
        if outcome == 'diagnostic-write-failed':
            raise OSError('Diagnostic write unavailable')
        path.write_text(json.dumps(value))
    service = SimpleNamespace(start=start, stop=stop)
    with subject.observe_task_lifecycle(service, tmp_path, SimpleNamespace(save=save), snapshot=snapshot):
        assert service.start() == 'started'
        if outcome == 'success':
            assert service.stop() == 'stopped'
        else:
            with pytest.raises(type(error)) as caught:
                service.stop()
            assert caught.value is error
    assert service.start is start and service.stop is stop
    assert calls == ['start', 'stop']
    assert snapshots == [False, False, False, outcome != 'success']
    if outcome != 'diagnostic-write-failed':
        records = json.loads((tmp_path / 'task-lifecycle-diagnostics-1.json').read_text())
        assert [row['operation'] for row in records] == ['start', 'stop']
        assert 'errorType' not in records[0]
        if outcome != 'success':
            assert records[1]['errorType'] == type(error).__name__
            assert len(records[1]['traceback']) <= 12000


def automatic_subject():
    spec = importlib.util.spec_from_file_location('automatic_packaged_update_native',
        Path(__file__).parent / 'fixtures/windows_packaged_update_native.py')
    subject = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(subject)
    return subject


@pytest.mark.parametrize('outcome', ['success', 'refused', 'superseded', 'not-stopped', 'timeout', 'cancelled'])
def test_automatic_observer_requires_one_completed_actual_request_without_replay(outcome):
    import asyncio
    subject = automatic_subject()
    request = {'id': 'owned-request', 'status': 'open', 'hold': {'run': 'actual-host'}}
    complete = {'request': {**request, 'status': 'closed', 'result': 'refreshed'},
                'record': {'request': request['id'], 'state': 'settled',
                           'result': 'refreshed', 'stoppedApp': True}}
    if outcome == 'refused':
        complete['request']['result'] = 'refused'
    elif outcome == 'superseded':
        complete['request']['id'] = 'different-request'
    elif outcome == 'not-stopped':
        complete['record']['stoppedApp'] = False
    frames = iter([{'request': None, 'record': None}, {'request': request, 'record': None}, complete])
    now, reads, writes = [0], [], []
    def read():
        reads.append(now[0])
        return {'request': request, 'record': None} if outcome == 'timeout' else next(frames)
    async def sleep(seconds):
        if outcome == 'cancelled':
            raise asyncio.CancelledError()
        now[0] += seconds
    call = subject.wait_automatic(read, writes.append, timeout=10, poll=5,
                                  clock=lambda: now[0], sleep=sleep)
    if outcome == 'success':
        assert asyncio.run(call) == complete
    else:
        with pytest.raises(asyncio.CancelledError if outcome == 'cancelled' else AssertionError):
            asyncio.run(call)
    assert len(reads) <= 3 and now[0] <= 10
    assert writes  # Original failure/progress remains evidence; no effect callback exists.


@pytest.mark.parametrize('ready', [True, False])
def test_automatic_fixture_acknowledges_only_after_real_start_and_observes_host_owned_request(tmp_path, monkeypatch, ready):
    import asyncio
    import sys
    from types import SimpleNamespace
    import amplifier_web
    # This cheap producer-input suite has no application dependencies. Model
    # only the external native owners to test fixture ordering; the hosted run
    # separately exercises the actual installed owners without substitutions.
    names = ['application_generations', 'windows_app_recovery', 'windows_consumer_payload',
             'windows_launcher_refresh', 'windows_launcher_task', 'windows_task_runtime', 'windows_installation']
    modules = []
    for name in names:
        module = SimpleNamespace()
        monkeypatch.setitem(sys.modules, 'amplifier_web.' + name, module)
        monkeypatch.setattr(amplifier_web, name, module, raising=False)
        modules.append(module)
    generations, recovery, native, owner, task, runtime, windows_installation = modules
    subject = automatic_subject()
    root, calls, saved = tmp_path, [], {}
    selected = {'revision': 'b' * 40, 'generation': 'c' * 32}
    baseline = {'version': '1.0.0', 'revision': 'a' * 40, 'delivery': {'sha256': 'e' * 64}}
    spec = SimpleNamespace(registration_id='registration')
    async def healthy(wait):
        calls.append('readiness')
        return ready
    service = SimpleNamespace(spec=spec, stop=lambda: calls.append('stop'),
        start=lambda: calls.append('start'), ready=healthy)
    owner.TaskService, owner.REQUEST = lambda home: service, 'request.json'
    owner._task_environment, owner.read_json, owner.unfinished = lambda *args: None, lambda *args: None, lambda *args: None
    task.query = lambda home: ({'exists': False}, None)
    runtime.read = lambda spec: {'phase': 'listening', 'run': 'verified'}
    native.record = lambda home: {'componentGraph': ['exact-graph'], 'extras': []}
    native.read = lambda root: {'revision': selected['revision']}
    generations.bootstrap_identity = lambda path: {'prefix': str(path), 'digest': 'f' * 64}
    generations.active = lambda home: selected
    windows_installation.saved_port = lambda home: 29473
    def prepare(spec, restart, old):
        assert calls == ['stop'] and all(restart['target'][key] == value for key, value in selected.items())
        assert len(restart['target']['attemptId']) == 32
        saved['restart'] = restart
        assert old['graph'] == ['exact-graph'] and old['pointer'] is None
        calls.append('prepared')
    recovery.prepare, recovery.read = prepare, lambda spec: {'status': 'prepared'}
    def acknowledge(spec, target):
        assert calls == ['stop', 'prepared', 'start', 'readiness'] and target == saved['restart']['target']
        calls.append('acknowledged')
        return True
    recovery.acknowledge = acknowledge
    async def wait(read, save):
        assert calls[-1] == 'acknowledged'
        calls.append('observe-only')
        return {'request': {'id': 'actual-request'}, 'record': {'stoppedApp': True}}
    monkeypatch.setattr(subject, 'wait_automatic', wait)
    def command(argv, **kwargs):
        assert argv[:3] == [root / 'host/python/python.exe', '-B', '-I']
        assert argv[-2:] == [root / 'host', 'owned-firewall']
        calls.append('installed-firewall-proof')
        return json.dumps({'programs': 40, 'mechanism': 'actual-firewall-query'})
    fixture = SimpleNamespace(call=command, save=lambda path, value: saved.__setitem__(path.name, value),
                              load=lambda *args: SimpleNamespace(app_state=lambda home: {}))
    call = subject.automatic_refresh(root, selected, baseline, tmp_path, 'owned-firewall', fixture)
    if ready:
        result = asyncio.run(call)
        assert result['ok'] and result['helperRetired'] and result['port'] == 29473
        assert calls[-3:] == ['observe-only', 'readiness', 'installed-firewall-proof']
        assert 'automatic-result.json' in saved
    else:
        with pytest.raises(AssertionError):
            asyncio.run(call)
        assert 'acknowledged' not in calls and 'observe-only' not in calls


@pytest.mark.parametrize('outcome', ['success', 'wrong-source', 'worker-still-running', 'original-error'])
def test_updated_chat_uses_replacement_python_keeps_failure_and_requires_exact_source(tmp_path, monkeypatch, outcome):
    import sys
    import amplifier_web
    from types import SimpleNamespace
    subject, saved, calls = automatic_subject(), {}, []
    receipt = {'revision': 'b' * 40, 'delivery': {'manifestSha256': 'c' * 64}}
    native = SimpleNamespace(read=lambda root: receipt)
    monkeypatch.setitem(sys.modules, 'amplifier_web.windows_consumer_payload', native)
    monkeypatch.setattr(amplifier_web, 'windows_consumer_payload', native, raising=False)
    error = RuntimeError('original worker failure')
    def call(argv, **options):
        calls.append(argv)
        assert argv[:3] == [tmp_path / 'host/python/python.exe', '-B', '-I']
        assert argv[argv.index('--manifest-sha256') + 1] == 'c' * 64
        assert argv[-2:] == ['--windows-firewall-group', 'owned-firewall']
        output = tmp_path / 'updated-first-chat-proof'; output.mkdir()
        value = {'ok': True, 'workersExited': outcome != 'worker-still-running', 'payloadUnchanged': True,
                 'completedGenerations': 1, 'source': 'a' * 40 if outcome == 'wrong-source' else 'b' * 40}
        (output / 'first-chat-result.json').write_text(json.dumps(value))
        if outcome == 'original-error':
            raise error
    fixture = SimpleNamespace(call=call, save=lambda path, value: saved.__setitem__(path.name, value))
    if outcome == 'success':
        assert subject.candidate_first_chat(tmp_path, tmp_path, 'owned-firewall', fixture)['ok']
    else:
        with pytest.raises(RuntimeError if outcome == 'original-error' else AssertionError) as caught:
            subject.candidate_first_chat(tmp_path, tmp_path, 'owned-firewall', fixture)
        if outcome == 'original-error':
            assert caught.value is error
    assert len(calls) == 1 and 'updated-first-chat-result.json' in saved
