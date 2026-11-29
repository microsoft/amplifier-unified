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
    assert steps.index(checkout) < steps.index(install) and steps.index(scan) < steps.index(install)
    assert any('host-acceptance/baseline-verification/evidence' in row.get('with', {}).get('path', '') for row in steps)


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
