"""An embedded host scan never qualifies a newly compiled outer installer."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import scan_windows_consumer as scans
from test_windows_consumer_scan import FakeDefender


@pytest.fixture
def desktop(tmp_path):
    directory = tmp_path / 'windows-setup'; directory.mkdir()
    client = dict(schema_version=1, product='amplifier-client-windows', version='0.1.0-preview.5',
                  source='a' * 40, targets=['windows-x86_64'], entrypoint='Amplifier.exe')
    host = dict(version='1.2.3', source='b' * 40, path='Amplifier/support/host/host.zip',
                format='zip', archive_sha256='c' * 64, manifest_sha256='d' * 64,
                asset_name='amplifier-unified-1.2.3-windows-x86_64.zip')
    setup = dict(schema_version=1, version='1.2.3', source='b' * 40, sha256='e' * 64,
                 bytes=1234, asset_name='AmplifierUnifiedSetup-1.2.3-windows-x64.exe')
    composition = tmp_path / 'desktop.json'
    composition.write_text(json.dumps(dict(schema_version=1, product='amplifier-desktop',
        target='windows-x86_64', client={**client, 'path': 'Amplifier'}, host=host, host_setup=setup)))
    artifact = directory / 'Amplifier-0.1.0-preview.5-full-windows-x64.exe'
    artifact.write_bytes(b'MZ outer fixture, distinct from embedded host setup')
    report = dict(schema_version=1, product='amplifier-client-windows-installer', kind='full',
        client=client, composition_sha256=scans.identity(composition)['sha256'], artifact=artifact.name,
        sha256=scans.identity(artifact)['sha256'], bytes=artifact.stat().st_size,
        compiler_sha256='f' * 64, compiler_version='6.4.3',
        build_tools={'scripts/package-installer.py': '1' * 64, 'installer/Amplifier.iss': '2' * 64},
        files=[], signed=False, public_acceptance=False)
    (directory / 'installer.json').write_text(json.dumps(report))
    return directory, composition, directory / 'windows-desktop-defender-scan.json'


def test_outer_scan_is_separate_and_verification_never_runs_installer_or_defender(desktop, monkeypatch):
    defender = FakeDefender()
    result = scans.scan_desktop(*desktop, defender=defender)
    assert result['status'] == 'clean' and result['kind'] == 'windows-desktop-defender-scan'
    assert len(defender.calls) == 1 and defender.calls[0].name.startswith('Amplifier-0.1.0-preview.5-full')
    assert result['source'] == 'a' * 40 and result['host']['source'] == 'b' * 40
    assert result['compiler']['fileVersion'] == '6.4.3'
    monkeypatch.setattr(scans.subprocess, 'run', lambda *a, **kw: pytest.fail('read-only verification'))
    assert scans.verify_desktop(*desktop) == result


@pytest.mark.parametrize('change', ['missing', 'host-scan', 'failed', 'unavailable', 'unknown', 'skipped',
    'changed-exe', 'changed-source', 'changed-host', 'changed-compiler', 'changed-receipt', 'changed-tools'])
def test_missing_inconclusive_or_different_outer_evidence_is_refused(desktop, change):
    scans.scan_desktop(*desktop, defender=FakeDefender())
    directory, composition, receipt = desktop
    value = json.loads(receipt.read_bytes())
    report_path = directory / 'installer.json'
    report = json.loads(report_path.read_bytes())
    if change == 'missing': receipt.unlink()
    elif change == 'host-scan':
        value['kind'] = 'windows-consumer-defender-scan'; receipt.write_text(json.dumps(value))
    elif change in {'failed', 'unavailable', 'unknown'}:
        value['status'] = change; receipt.write_text(json.dumps(value))
    elif change == 'skipped':
        value['assets'][0]['status'] = 'skipped'; receipt.write_text(json.dumps(value))
    elif change == 'changed-exe': (directory / report['artifact']).write_bytes(b'MZ replaced')
    elif change == 'changed-source':
        report['client']['source'] = '0' * 40; report_path.write_text(json.dumps(report))
    elif change == 'changed-host':
        composed = json.loads(composition.read_bytes()); composed['host']['source'] = '0' * 40
        composition.write_text(json.dumps(composed))
    else:
        if change == 'changed-compiler': report['compiler_sha256'] = '0' * 64
        elif change == 'changed-tools': report['build_tools']['installer/Amplifier.iss'] = '0' * 64
        else: report['signed'] = True
        report_path.write_text(json.dumps(report))
    with pytest.raises((ValueError, FileNotFoundError)):
        scans.verify_desktop(*desktop)


@pytest.mark.parametrize('change', ['escape', 'symlink', 'client-only', 'host-source', 'arm64'])
def test_invalid_selection_never_reaches_scanner(desktop, change):
    directory, composition, receipt = desktop
    report_path = directory / 'installer.json'; report = json.loads(report_path.read_bytes())
    if change == 'escape': report['artifact'] = '../other.exe'
    elif change == 'client-only': report['kind'] = 'client-only'
    elif change == 'arm64': report['client']['targets'] = ['windows-aarch64']
    elif change == 'symlink':
        artifact = directory / report['artifact']; target = directory.parent / 'original.exe'
        artifact.rename(target); artifact.symlink_to(target)
    else:
        composed = json.loads(composition.read_bytes()); composed['host_setup']['source'] = '0' * 40
        composition.write_text(json.dumps(composed)); report['composition_sha256'] = scans.identity(composition)['sha256']
    report_path.write_text(json.dumps(report))
    defender = FakeDefender()
    assert scans.scan_desktop(*desktop, defender=defender)['status'] == 'inconclusive'
    assert not defender.calls


@pytest.mark.parametrize('outcome', ['detected', 'timeout', 'definitions', 'replaced'])
def test_original_failed_scan_is_finite_preserved_and_cannot_qualify(desktop, outcome):
    defender = FakeDefender()
    def effect(path):
        if outcome == 'timeout': raise subprocess.TimeoutExpired(['MpCmdRun'], 600)
        if outcome == 'definitions': defender.observation['signature'] = 'updated'
        if outcome == 'replaced': path.write_bytes(b'MZ changed during scan')
        return subprocess.CompletedProcess([], 2 if outcome == 'detected' else 0, 'bounded detail', '')
    defender.effect = effect
    result = scans.scan_desktop(*desktop, defender=defender)
    assert result['status'] in {'not-clean', 'inconclusive'} and len(defender.calls) == 1
    original = desktop[2].read_bytes()
    with pytest.raises(ValueError): scans.scan_desktop(*desktop, defender=defender)
    assert desktop[2].read_bytes() == original and len(defender.calls) == 1
    with pytest.raises(ValueError): scans.verify_desktop(*desktop)


def test_workflow_scans_outer_before_execution_and_rechecks_before_handoff():
    text = (Path(__file__).parents[1] / '.github/workflows/consumer-desktop-candidates.yml').read_text()
    assert text.index('scan-desktop --producer') < text.index('& native-source/scripts/test-installer.ps1')
    assert text.rindex('verify-desktop --producer') > text.index('& native-source/scripts/test-installer.ps1')
    assert text.rindex('verify-desktop --producer') < text.index('- uses: actions/upload-artifact@')
    assert 'tests/test_windows_desktop_scan.py' in text
    assert 'tests/test_windows_retained_scan_selection.py' in text
    assert 'tests/test_windows_consumer_definition_refresh.py -q' in text
