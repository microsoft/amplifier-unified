"""Hosted sealed-payload Work check, without installation or service changes.

The existing first-chat fixture owns the worker and synthetic loopback provider.
Existing native helpers own process containment and per-payload firewall rules.
"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid

from amplifier_web.release_channels import target as native_target


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def retain_receipts(subject, output):
    """Keep only the three existing public fixture receipts after its Job settles."""
    retained = []
    for name, limit in (('first-chat-result.json', 1024 * 1024),
                        ('payload-before.json', 64 * 1024 * 1024),
                        ('payload-after.json', 64 * 1024 * 1024)):
        path = subject / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or getattr(info, 'st_file_attributes', 0) & 0x400
                or info.st_size > limit):
            raise ValueError('Fixture receipts must be bounded regular files')
        with path.open('rb') as stream:
            raw = stream.read(limit + 1)
        if len(raw) > limit:
            raise ValueError('Fixture receipt exceeds its bound')
        output.mkdir(parents=True, exist_ok=True)
        with (output / name).open('xb') as stream:
            stream.write(raw)
        retained.append(name)
    return retained


def run(payload, manifest_sha256, output):
    helpers = load('worker_only_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()  # Refuse kept/non-Windows hosts before any effects.
    payload, output = Path(payload).resolve(strict=True), Path(output).absolute()
    raw = (payload / 'bundle.json').read_bytes()
    manifest = json.loads(raw)
    if (hashlib.sha256(raw).hexdigest() != manifest_sha256
            or manifest.get('target') != native_target()
            or not manifest.get('target', '').startswith('windows-')
            or manifest.get('python') != 'python/python.exe'
            or Path(sys.executable).resolve() != payload / 'python/python.exe'):
        raise ValueError('Use the exact sealed Windows payload and its private interpreter')
    control = output.with_name(output.name + '-control')
    if output.exists() or control.exists():
        raise ValueError('Preserve the original first-chat evidence; use a new output')
    # RUNNER_TEMP is an artifact location, not a private app-data root. Reuse
    # the maintained native fixture's ordinary-user temp selection; never
    # change permissions on the runner's existing folders.
    subject = helpers.canonical_temp() / ('sealed-work-' + uuid.uuid4().hex)
    if os.path.lexists(subject):
        raise ValueError('Use a new owned subject folder')
    programs = sorted(payload.rglob('*.exe'))
    native = load('worker_only_firewall', 'windows_packaged_host_native.py')
    group = 'AmplifierPackaged-' + uuid.uuid4().hex
    started = time.monotonic()
    report = {'schemaVersion': 1, 'status': 'FAIL', 'stage': 'firewall',
              'source': manifest['source'], 'target': manifest['target'], 'manifestSha256': manifest_sha256,
              'subjectRoot': str(subject),
              'firewallGroup': group, 'rulesRemoved': False,
              'installedAcceptance': 'not-run', 'publicAcceptance': False,
              'limits': 'Shipped payload programs only; synthetic loopback inference, not live provider acceptance.'}
    control.mkdir(parents=True)
    # This private helper module has its own evidence directory. Reuse its Job
    # settlement rules without sharing another fixture's ownership record.
    helpers.evidence = lambda: control
    helpers.save(control / 'ownership.json', {'root': str(payload), 'jobsSettled': True})
    try:
        report['firewallRules'] = int(native.firewall('add', group, programs))
        if report['firewallRules'] != len(programs):
            raise RuntimeError('Every payload executable needs its owned firewall rule')
        report['stage'] = 'work-first-chat'
        with helpers.token_user_default_owner():
            asyncio.run(helpers.owned_command([
                str(payload / 'python/python.exe'), '-B', '-I',
                str(Path(__file__).with_name('consumer_first_chat.py')),
                '--payload', str(payload), '--manifest-sha256', manifest_sha256,
                '--output', str(subject), '--windows-firewall-group', group,
            ], payload, env=dict(os.environ), cwd=payload, timeout=420, diagnostics=True))
        result = json.loads((subject / 'first-chat-result.json').read_text())
        if (any(result.get(key) is not True for key in
                ('ok', 'externalNetworkBlocked', 'workersExited', 'payloadUnchanged'))
                or result.get('source') != manifest['source']):
            raise RuntimeError('The original Work result or payload cleanup did not pass')
        report['firstChatPassed'] = True
    except BaseException as error:
        report['errorType'] = type(error).__name__
        raise
    finally:
        try:
            ownership = json.loads((control / 'ownership.json').read_text())
            report['jobsSettled'] = ownership.get('jobsSettled') is True
            if not report['jobsSettled']:
                # Do not remove network containment from an unsettled process.
                raise RuntimeError('Owned processes did not settle; keep their firewall rules')
            native.firewall('remove', group)
            report['rulesRemoved'] = True
            report['retainedReceipts'] = retain_receipts(subject, output)
            if report.get('firstChatPassed') is True:
                report.update(status='PASS', stage='complete')
        except BaseException as error:
            report['cleanupErrorType'] = type(error).__name__
            raise
        finally:
            report['elapsedSeconds'] = round(time.monotonic() - started, 3)
            report['remainingResources'] = 'Synthetic first-chat files stay with the disposable runner; disposal not observed here.'
            helpers.save(control / 'result.json', report)
    return report


def original_selection(original, jobs, artifact, *, run_id, attempt, source, digest):
    """This one failed worker step is not a general failed-producer waiver."""
    repository = 'microsoft/amplifier-unified'
    if (str(original.get('id')) != run_id or original.get('run_attempt') != attempt
            or original.get('head_sha') != source or original.get('status') != 'completed'
            or original.get('conclusion') != 'failure'
            or original.get('path') != '.github/workflows/consumer-host-candidates.yml'
            or any(original.get(key, {}).get('full_name') != repository
                   for key in ('repository', 'head_repository'))):
        raise ValueError('Select the exact original failed native run and attempt')
    rows = jobs.get('jobs', [])
    if jobs.get('total_count') != len(rows):
        raise ValueError('Retain the complete original attempt job listing')
    native = [row for row in rows if row.get('name') == 'native (windows-x86_64, windows-2025, x64)']
    if len(native) != 1 or native[0].get('conclusion') != 'failure':
        raise ValueError('Select the original Windows worker failure')
    steps = {step['name']: step for step in native[0]['steps']}
    failed = [step['name'] for step in native[0]['steps'] if step.get('conclusion') == 'failure']
    worker = 'Check the sealed Windows Work worker without installing a service'
    if (failed != [worker]
            or steps.get('Materialize native wheels and seal the complete payload', {}).get('conclusion') != 'success'
            or any(steps.get(name, {}).get('conclusion') != 'skipped' for name in (
                'Exercise native Windows installation and owned scheduled host',
                'Qualify existing classic Setup and retained worker without package-network access'))
            or any(row.get('conclusion') not in {'success', 'skipped'} for row in rows if row is not native[0])):
        raise ValueError('Only the original package-only worker failure may be requalified')
    if (artifact.get('name') != 'consumer-host-windows-x86_64' or artifact.get('expired') is not False
            or artifact.get('workflow_run', {}).get('id') != int(run_id)
            or artifact.get('workflow_run', {}).get('head_sha') != source
            or artifact.get('digest') != 'sha256:' + digest
            or type(artifact.get('size_in_bytes')) is not int
            or not 0 < artifact['size_in_bytes'] <= 16 * 1024**3):
        raise ValueError('Select the unchanged original artifact identity and digest')
    return {'runId': int(run_id), 'attempt': attempt, 'source': source,
            'conclusion': 'failure', 'failedSteps': failed,
            'artifact': {key: artifact[key] for key in ('id', 'name', 'size_in_bytes', 'digest')}}


def original_cleanup(folder, candidate, source):
    read = lambda name: json.loads((folder / name).read_bytes())
    scope = read('windows-acceptance-scope.json')
    result = read('first-chat-control/result.json')
    ownership = read('first-chat-control/ownership.json')
    command = read('first-chat-control/preparation-command.json')
    inputs = read('producer-inputs.json')
    if (scope != {'schemaVersion': 1, 'installedAcceptance': 'not-requested',
                  'firstChatScope': 'sealed-payload', 'publicAcceptance': False}
            or inputs.get('producerSource') != source or inputs.get('applicationSource') != source
            or candidate.get('source') != source
            or result.get('schemaVersion') != 1 or result.get('status') != 'FAIL'
            or result.get('stage') != 'work-first-chat'
            or result.get('source') != candidate['source']
            or result.get('manifestSha256') != candidate['manifestSha256']
            or result.get('installedAcceptance') != 'not-run' or result.get('publicAcceptance') is not False
            or any(result.get(key) is not True for key in ('jobsSettled', 'rulesRemoved'))
            or result.get('cleanupErrorType') or ownership.get('jobsSettled') is not True
            or command.get('settled') is not True or type(command.get('exitCode')) is not int
            or command['exitCode'] == 0):
        raise ValueError('Original worker scope and completed cleanup must remain intact')
    return result


def original_compiler_sources(folder, producer, source, names):
    """Compare retained bytes to Git objects, independent of checkout line endings."""
    retained = json.loads((folder / 'producer-scripts.json').read_bytes())
    rows = retained.get('files', [])
    if (retained.get('source') != source or retained.get('schema') != 1
            or retained.get('directory') != 'producer-scripts'
            or len(rows) != len(names) or {row.get('file') for row in rows} != set(names)):
        raise ValueError('Original compiler source selection changed')
    directory = folder / 'producer-scripts'
    for name in names:
        row = next(row for row in rows if row['file'] == name)
        raw = subprocess.check_output(['git', 'cat-file', 'blob', f'{source}:scripts/{name}'],
                                      cwd=producer)
        if (row.get('path') != 'scripts/' + name or row.get('bytes') != len(raw)
                or row.get('sha256') != hashlib.sha256(raw).hexdigest()
                or row.get('gitBlob') != hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
                or (directory / name).read_bytes() != raw):
            raise ValueError('Original compiler sources differ from the pinned Git objects')
    return directory


def prepare_original(*, run_id, attempt, source, artifact_digest, producer, output):
    """Use the original artifact; never build or relax the publisher's run rule."""
    helpers = load('worker_original_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()
    if (not re.fullmatch(r'[1-9][0-9]*', run_id) or type(attempt) is not int or attempt < 1
            or not re.fullmatch(r'[a-f0-9]{40}', source)
            or not re.fullmatch(r'[a-f0-9]{64}', artifact_digest)):
        raise ValueError('Select exact original run, attempt, source and artifact digest')
    output, producer = Path(output).absolute(), Path(producer).resolve(strict=True)
    if output.exists() or subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=producer, text=True).strip() != source:
        raise ValueError('Use a new output and exact original producer checkout')
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    sys.path.insert(1, str(Path(__file__).resolve().parents[2]))
    from consumer_release_handoff import Github, extract_artifact, qualify_native, WINDOWS_SOURCES
    from windows_consumer_release import verify_packaged
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.app_component_graph import digest as graph_digest
    github = Github()
    base = 'repos/microsoft/amplifier-unified/actions'
    original = github.json(f'{base}/runs/{run_id}/attempts/{attempt}')
    jobs = github.json(f'{base}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    listing = github.json(f'{base}/runs/{run_id}/artifacts?per_page=100')
    artifacts = [row for row in listing.get('artifacts', []) if row.get('name') == 'consumer-host-windows-x86_64']
    if listing.get('total_count') != len(listing.get('artifacts', [])) or len(artifacts) != 1:
        raise ValueError('Original artifact listing is incomplete or ambiguous')
    artifact = artifacts[0]
    selection = original_selection(original, jobs, artifact, run_id=run_id, attempt=attempt,
                                   source=source, digest=artifact_digest)
    output.mkdir()
    helpers.save(output / 'selection.json', {'status': 'verifying', 'scope': 'sealed-worker-only',
                                           'original': selection, 'publicAcceptance': False})
    transport = output / 'original.transport.zip'
    with transport.open('xb') as stream:
        subprocess.run(['gh', 'api', f'{base}/artifacts/{artifact["id"]}/zip'],
                       stdout=stream, check=True, timeout=300)
    with transport.open('rb') as stream:
        actual = hashlib.file_digest(stream, 'sha256').hexdigest()
    if actual != artifact_digest or transport.stat().st_size != artifact['size_in_bytes']:
        raise ValueError('Original artifact transport changed')
    folder = output / 'original'
    extract_artifact(transport, folder)
    candidate = json.loads((folder / 'candidate.json').read_bytes())
    cleanup = original_cleanup(folder, candidate, source)
    candidate, graph = qualify_native(folder, source=candidate['source'], version=candidate['version'], target='windows-x86_64')
    compiler_sources = original_compiler_sources(folder, producer, source, WINDOWS_SOURCES)
    archive = folder / 'archive' / f'amplifier-unified-{candidate["version"]}-windows-x86_64.zip'
    verify_packaged(folder / 'windows-setup', archive, candidate['source'], candidate['version'],
                    archive_sha256=candidate['sha256'], manifest_sha256=candidate['manifestSha256'],
                    script_dir=compiler_sources)
    payload = output / 'payload'
    stage_archive(archive, payload, expected_archive_sha256=candidate['sha256'],
                  expected_sha256=candidate['manifestSha256'], target='windows-x86_64')
    evidence = output / 'evidence'; evidence.mkdir()
    for name in ('candidate.json', 'producer-inputs.json', 'windows-acceptance-scope.json',
                 'first-chat-control/result.json', 'first-chat-control/preparation-command.json',
                 'windows-setup/windows-defender-scan.json', 'windows-setup/windows-consumer-release.json'):
        destination = evidence / name; destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / name, destination)
    result = {'status': 'verified-original', 'scope': 'sealed-worker-only', 'original': selection,
              'version': candidate['version'], 'source': candidate['source'],
              'archiveSha256': candidate['sha256'], 'manifestSha256': candidate['manifestSha256'],
              'componentGraphSha256': graph_digest(graph), 'originalCleanup': cleanup,
              'installedAcceptance': 'not-run', 'publicAcceptance': False,
              'limits': 'Unchanged original payload; original workflow failure is retained. New worker result is separate.'}
    helpers.save(output / 'selection.json', result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--payload', type=Path)
    mode.add_argument('--original-run-id')
    parser.add_argument('--manifest-sha256')
    parser.add_argument('--original-attempt', type=int)
    parser.add_argument('--original-source')
    parser.add_argument('--artifact-sha256')
    parser.add_argument('--producer-source', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.original_run_id:
        if args.manifest_sha256 or not all((args.original_attempt, args.original_source, args.artifact_sha256, args.producer_source)):
            parser.error('Original qualification requires exact run, attempt, source, digest and producer checkout')
        result = prepare_original(run_id=args.original_run_id, attempt=args.original_attempt,
            source=args.original_source, artifact_digest=args.artifact_sha256,
            producer=args.producer_source, output=args.output)
    else:
        if not args.manifest_sha256 or any((args.original_attempt, args.original_source, args.artifact_sha256, args.producer_source)):
            parser.error('Payload qualification requires its manifest, without original-selection arguments')
        result = run(args.payload, args.manifest_sha256, args.output)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
