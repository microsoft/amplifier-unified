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
                                   'original-detected', 'asset-detected', 'receipt-link', 'producer-link'])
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
    elif fault in {'original-detected', 'asset-detected'}:
        value = json.loads(inputs[2].read_bytes())
        if fault == 'original-detected': value['status'] = 'detected'
        else: value['assets'] = [{'status': 'detected'}]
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
