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
