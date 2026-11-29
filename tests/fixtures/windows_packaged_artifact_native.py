"""Qualify an exact retained host artifact without rebuilding its installed bytes."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys


def select_later_scan(producer, archive, receipt, expected_sha256, run_id, output):
    """Qualify an explicit later observation without rewriting producer history."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    from scan_windows_consumer import REPORT, verify
    if not re.fullmatch(r'[a-f0-9]{64}', expected_sha256 or '') or not re.fullmatch(r'[1-9][0-9]*', run_id or ''):
        raise ValueError('A later scan requires its exact run and receipt SHA256.')
    if producer.is_symlink() or not producer.is_dir():
        raise ValueError('Select a regular original producer directory.')
    for path in (producer / REPORT, receipt):
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 128 * 1024:
            raise ValueError('Retain bounded regular original and later scan receipts.')
    original = (producer / REPORT).read_bytes()
    original_value = json.loads(original)
    if (original_value.get('status') not in {'clean', 'inconclusive', 'unavailable'}
            or any(row.get('status') in {'detected', 'detected-or-error'}
                   or row.get('exitCode', 0) != 0 for row in original_value.get('assets', []))):
        raise ValueError('A later clean scan does not resolve an earlier detection.')
    selected = receipt.read_bytes()
    if hashlib.sha256(selected).hexdigest() != expected_sha256:
        raise ValueError('The selected later scan receipt changed.')
    value = verify(producer, archive, receipt)
    destination = output / 'later-scan-verified-producer'
    if destination.exists():
        raise ValueError('Preserve the previous verification attempt; do not replay it.')
    for path in producer.rglob('*'):
        if path.is_symlink() or not (path.is_dir() or stat.S_ISREG(path.stat().st_mode)):
            raise ValueError('Producer verification inputs cannot contain links or special files.')
    evidence = output / 'evidence'
    evidence.mkdir(parents=True, exist_ok=True)
    if any((evidence / name).exists() for name in ('original-windows-defender-scan.json',
            'later-windows-defender-scan.json', 'later-scan-selection.json')):
        raise ValueError('Preserve the previous scan selection evidence; do not replay it.')
    (evidence / 'original-windows-defender-scan.json').write_bytes(original)
    (evidence / 'later-windows-defender-scan.json').write_bytes(selected)
    try:
        shutil.copytree(producer, destination)
        # Only the private verification copy receives the later observation.
        # The executables, compiler input, build report and original archive stay
        # byte-for-byte the same and the selected-source verifier still runs.
        (destination / REPORT).write_bytes(selected)
        verify(destination, archive, destination / REPORT)
        if (producer / REPORT).read_bytes() != original or receipt.read_bytes() != selected:
            raise ValueError('Scan inputs changed while qualifying the private copy.')
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    qualification = {'runId': run_id, 'receiptSha256': expected_sha256,
                     'originalReceiptSha256': hashlib.sha256(original).hexdigest(),
                     'originalStatus': original_value['status'],
                     'laterStatus': value['status'], 'source': value['source'],
                     'compiler': value['compiler'], 'assets': value['assets'],
                     'scope': 'Later exact-artifact observation; original producer result is unchanged'}
    (evidence / 'later-scan-selection.json').write_text(json.dumps(qualification, indent=2) + '\n', encoding='utf-8')
    return destination, qualification


def qualify_baseline(artifact, producer_source, output, *, later_receipt=None,
                     later_sha256=None, later_run_id=None):
    """Keep the prior candidate's source and scan policy independent of the new one."""
    if producer_source is None:
        raise ValueError('A retained baseline requires its exact producer source.')
    plan = json.loads((artifact / 'windows-setup/windows-consumer-plan.json').read_bytes())
    if (plan.get('kind') != 'windows-consumer-packaged'
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', plan.get('version', ''))
            or not re.fullmatch('[a-f0-9]{40}', plan.get('source', ''))):
        raise ValueError('Select an exact prior complete Windows host artifact.')
    archive = artifact / 'archive' / f"amplifier-unified-{plan['version']}-windows-x86_64.zip"
    producer, scan = artifact / 'windows-setup', None
    if later_receipt is not None:
        producer, scan = select_later_scan(producer, archive, later_receipt,
                                           later_sha256, later_run_id, output)
    elif later_sha256 or later_run_id:
        raise ValueError('A baseline later scan requires its retained receipt.')
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    from package_consumer_desktop import verify_windows_setup
    delivery = plan['delivery']
    verify_windows_setup(producer, archive, plan, delivery['sha256'], delivery['manifestSha256'],
                         producer_source, current_verifier=scan is not None)
    evidence = output / 'evidence'; evidence.mkdir(parents=True, exist_ok=True)
    record = {'source': plan['source'], 'version': plan['version'], 'delivery': delivery,
              'laterScanQualification': scan,
              'fixtureSource': subprocess.check_output(['git', 'rev-parse', 'HEAD'],
                  cwd=Path(__file__).resolve().parents[2], text=True).strip(),
              'policy': 'Current verifier and retained compiler inputs' if scan else 'Original selected-source verifier'}
    (evidence / 'baseline-selection.json').write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
    return producer, plan, scan


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--artifact', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--producer-source', type=Path, required=True)
    parser.add_argument('--baseline-artifact', type=Path)
    parser.add_argument('--baseline-producer-source', type=Path)
    parser.add_argument('--baseline-later-scan-receipt', type=Path)
    parser.add_argument('--baseline-later-scan-sha256')
    parser.add_argument('--baseline-later-scan-run-id')
    parser.add_argument('--later-scan-receipt', type=Path)
    parser.add_argument('--later-scan-sha256')
    parser.add_argument('--later-scan-run-id')
    parser.add_argument('--automatic-refresh', action='store_true')
    args = parser.parse_args()
    if args.automatic_refresh and args.baseline_artifact is None:
        raise ValueError('Automatic refresh qualification requires an exact earlier payload.')
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('This qualification runs only on its disposable Windows runner')
    source = Path(__file__).resolve().parents[2]
    plan = json.loads((args.artifact / 'windows-setup/windows-consumer-plan.json').read_bytes())
    if (plan.get('kind') != 'windows-consumer-packaged'
            or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+', plan.get('version', ''))):
        raise ValueError('Select an exact complete Windows host artifact')
    sys.path.insert(0, str(source / 'scripts'))
    from package_consumer_desktop import verify_windows_setup
    delivery = plan['delivery']
    archive = args.artifact / 'archive' / f"amplifier-unified-{plan['version']}-windows-x86_64.zip"
    args.output.mkdir(parents=True, exist_ok=False)
    producer, scan_qualification = args.artifact / 'windows-setup', None
    if args.later_scan_receipt is not None:
        producer, scan_qualification = select_later_scan(producer, archive, args.later_scan_receipt,
            args.later_scan_sha256, args.later_scan_run_id, args.output)
    elif args.later_scan_sha256 or args.later_scan_run_id:
        raise ValueError('A later scan identity requires its retained receipt.')
    verify_windows_setup(producer, archive, plan,
                         delivery['sha256'], delivery['manifestSha256'], args.producer_source,
                         current_verifier=scan_qualification is not None)
    sys.path.insert(0, str(source))
    from amplifier_web.consumer_bundles import stage_archive
    controller = args.output / 'controller-payload'
    stage_archive(archive, controller, expected_archive_sha256=delivery['sha256'],
                  expected_sha256=delivery['manifestSha256'], target='windows-x86_64')
    fixture_revision = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=source, text=True).strip()
    if scan_qualification is not None:
        scan_qualification['verification'] = {
            'compilerInputRevision': plan['source'], 'policyRevision': fixture_revision,
            'policy': 'Current canonical package and on-demand scan verification against exact retained compiler inputs',
            'historicalVerifierVerdict': 'Not claimed; original historical policy results remain separate'}
        (args.output / 'evidence/later-scan-selection.json').write_text(
            json.dumps(scan_qualification, indent=2) + '\n', encoding='utf-8')
    (args.output / 'selection.json').write_text(json.dumps({
        'source': plan['source'], 'producerSource': plan['source'], 'version': plan['version'], 'delivery': delivery,
        'fixtureSource': fixture_revision,
        'laterScanQualification': scan_qualification,
    }, indent=2) + '\n', encoding='utf-8')
    command = [controller / 'python/python.exe', '-B', '-I', Path(__file__).with_name('windows_packaged_host_native.py'),
               '--archive', archive, '--archive-sha256', delivery['sha256'],
               '--manifest-sha256', delivery['manifestSha256'], '--producer', producer,
               '--producer-source', args.producer_source,
               '--output', args.output / 'evidence']
    if scan_qualification is not None:
        command += ['--current-verifier']
    if args.automatic_refresh:
        command += ['--automatic-refresh']
    if args.baseline_artifact:
        baseline_producer, baseline_plan, baseline_scan = qualify_baseline(
            args.baseline_artifact, args.baseline_producer_source, args.output / 'baseline-verification',
            later_receipt=args.baseline_later_scan_receipt,
            later_sha256=args.baseline_later_scan_sha256, later_run_id=args.baseline_later_scan_run_id)
        if baseline_plan['version'] == plan['version'] or baseline_plan['source'] == plan['source']:
            raise ValueError('Update qualification requires distinct original versions and sources.')
        command += ['--baseline-artifact', args.baseline_artifact,
                    '--baseline-producer', baseline_producer,
                    '--baseline-producer-source', args.baseline_producer_source]
        if baseline_scan is not None:
            command += ['--baseline-current-verifier']
    raise SystemExit(subprocess.run(list(map(str, command)), cwd=source).returncode)


if __name__ == '__main__':
    main()
