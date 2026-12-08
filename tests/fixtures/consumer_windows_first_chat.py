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

TARGETS = {'windows-x86_64': ('windows-2025', 'x64'),
           'windows-aarch64': ('windows-11-arm', 'arm64')}
# Offline configuration qualification precedes Work in the same contained child.
# Give that added check its own allowance without reducing Work's existing time.
CONFIGURATION_QUALIFICATION_SECONDS = 300


def native_target():
    from amplifier_web.release_channels import target
    return target()


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def retain_receipts(subject, output):
    """Keep the bounded public fixture receipts after its Job settles."""
    retained = []
    for name, limit in (('first-chat-result.json', 1024 * 1024),
                        ('configuration-closure-result.json', 1024 * 1024),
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


def stage_owned_generation(payload, manifest_sha256, archive, archive_sha256, subject, generation):
    """The normal staging owner supplies proof; this fixture activates nothing."""
    helpers = load('worker_stage_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()
    from amplifier_web.consumer_updates import stage_candidate, runtime_qualification, runtime_delivery
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.windows_files import directory
    runtime = load_runtime(payload, expected_sha256=manifest_sha256)
    subject = Path(subject).absolute()
    if (subject.parent != helpers.canonical_temp() or not re.fullmatch(r'sealed-work-[a-f0-9]{32}', subject.name)
            or os.path.lexists(subject) or runtime.manifest['target'] != native_target()
            or Path(sys.executable).resolve() != runtime.python):
        raise ValueError('Stage only a new owned home with this exact native interpreter')
    home = subject / 'app'
    with helpers.token_user_default_owner():
        for path in (subject, home):
            with directory(path, owned_root=subject, create=True):
                pass
        version, target = runtime.manifest['version'], runtime.manifest['target']
        delivery = {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{version}/'
                           f'amplifier-unified-{version}-{target}.zip',
                    'sha256': archive_sha256, 'manifestSha256': manifest_sha256, 'target': target}
        staged = asyncio.run(stage_candidate(home, archive, delivery=delivery,
            revision=runtime.manifest['source'], version=version, target=target, generation=generation))
        staged_payload = staged['folder'] / 'payload'
        bound, _ = runtime_qualification(home, staged_payload)
        runtime_delivery(load_runtime(staged_payload, expected_sha256=manifest_sha256), bound)
        if (home / 'updates/application-active.json').exists():
            raise RuntimeError('The fixture must not activate a generation')
        result = {'home': str(home), 'payload': str(staged_payload), 'revision': staged['revision'],
                  'generation': staged['generation'], 'componentDigest': staged['componentDigest'],
                  'manifestSha256': manifest_sha256, 'activated': False}
        helpers.save(subject / 'staged-generation.json', result)
    return result


def run(payload, manifest_sha256, output, *, archive, archive_sha256,
        configuration=None, configuration_sha256=None):
    helpers = load('worker_only_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()  # Refuse kept/non-Windows hosts before any effects.
    configuration_args = []
    if (configuration is None) != (configuration_sha256 is None):
        raise ValueError('Configuration proof requires its producer binding')
    if configuration is not None:
        configuration = Path(configuration).absolute()
        if (configuration.is_symlink() or not configuration.is_file()
                or configuration.stat().st_size > 1024 * 1024):
            raise ValueError('Configuration differs from its producer binding')
        with configuration.open('rb') as stream:
            raw_configuration = stream.read(1024 * 1024 + 1)
        if len(raw_configuration) > 1024 * 1024 or hashlib.sha256(raw_configuration).hexdigest() != configuration_sha256:
            raise ValueError('Configuration differs from its producer binding')
        configuration_args = ['--configuration', str(configuration), '--configuration-sha256', configuration_sha256]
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
    from amplifier_web.application_generations import directory as generation_directory
    generation = uuid.uuid4().hex
    home = subject / 'app'
    staged_payload = generation_directory(home, manifest['source'], generation) / 'payload'
    programs = sorted(payload.rglob('*.exe'))
    programs += [staged_payload / path.relative_to(payload) for path in programs]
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
        report['stage'] = 'stage-owned-generation'
        with helpers.token_user_default_owner():
            asyncio.run(helpers.owned_command([
                str(payload / 'python/python.exe'), '-B', '-I', str(Path(__file__)),
                '--payload', str(payload), '--manifest-sha256', manifest_sha256,
                '--archive', str(archive), '--archive-sha256', archive_sha256,
                '--stage-generation', generation, '--output', str(subject),
            ], payload, env=dict(os.environ), cwd=payload, timeout=480, diagnostics=True))
        shutil.copyfile(control / 'preparation-command.json', control / 'staging-command.json')
        bound = json.loads((subject / 'staged-generation.json').read_bytes())
        if (bound.get('home') != str(home) or bound.get('payload') != str(staged_payload)
                or bound.get('revision') != manifest['source'] or bound.get('generation') != generation
                or bound.get('manifestSha256') != manifest_sha256 or bound.get('activated') is not False):
            raise RuntimeError('Staging did not qualify the exact owned generation')
        helpers.save(control / 'staged-generation.json', bound)
        report['stage'] = 'work-first-chat'
        with helpers.token_user_default_owner():
            asyncio.run(helpers.owned_command([
                str(staged_payload / 'python/python.exe'), '-B', '-I',
                str(Path(__file__).with_name('consumer_first_chat.py')),
                '--payload', str(staged_payload), '--manifest-sha256', manifest_sha256,
                '--output', str(subject / 'work'), '--qualified-home', str(home),
                '--windows-firewall-group', group,
                *configuration_args,
            ], payload, env=dict(os.environ), cwd=payload,
                timeout=420 + (CONFIGURATION_QUALIFICATION_SECONDS if configuration is not None else 0),
                diagnostics=True))
        result = json.loads((subject / 'work/first-chat-result.json').read_text())
        if (any(result.get(key) is not True for key in
                ('ok', 'externalNetworkBlocked', 'workersExited', 'payloadUnchanged'))
                or result.get('source') != manifest['source']):
            raise RuntimeError('The original Work result or payload cleanup did not pass')
        if configuration is not None:
            closure = json.loads((subject / 'work/configuration-closure-result.json').read_bytes())
            if (closure.get('ok') is not True or closure.get('payloadUnchanged') is not True
                    or closure.get('configurationSha256') != configuration_sha256
                    or closure.get('manifestSha256') != manifest_sha256 or closure.get('dependencyInstallCount') != 0):
                raise RuntimeError('The declared configuration did not pass offline closure proof')
            report['configurationSha256'] = configuration_sha256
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
            report['retainedReceipts'] = retain_receipts(subject / 'work', output)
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


def original_selection(original, jobs, artifact, *, run_id, attempt, source, digest,
                       target='windows-x86_64'):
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
    if target not in TARGETS:
        raise ValueError('Select a maintained Windows native target')
    runner, architecture = TARGETS[target]
    native = [row for row in rows if row.get('name') == f'native ({target}, {runner}, {architecture})']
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
    if (artifact.get('name') != 'consumer-host-' + target or artifact.get('expired') is not False
            or artifact.get('workflow_run', {}).get('id') != int(run_id)
            or artifact.get('workflow_run', {}).get('head_sha') != source
            or artifact.get('digest') != 'sha256:' + digest
            or type(artifact.get('size_in_bytes')) is not int
            or not 0 < artifact['size_in_bytes'] <= 16 * 1024**3):
        raise ValueError('Select the unchanged original artifact identity and digest')
    return {'runId': int(run_id), 'attempt': attempt, 'source': source, 'target': target,
            'conclusion': 'failure', 'failedSteps': failed,
            'artifact': {key: artifact[key] for key in ('id', 'name', 'size_in_bytes', 'digest')}}


def original_cleanup(folder, candidate, source, *, application_source=None, target='windows-x86_64'):
    read = lambda name: json.loads((folder / name).read_bytes())
    application_source = application_source or source
    if target not in TARGETS:
        raise ValueError('Select a maintained Windows native target')
    scope_path = folder / 'windows-acceptance-scope.json'
    if target == 'windows-x86_64':
        scope = read('windows-acceptance-scope.json')
        expected_scope = {'schemaVersion': 1, 'installedAcceptance': 'not-requested',
                          'firstChatScope': 'sealed-payload', 'publicAcceptance': False}
        if 'sameReleaseRepair' in scope:
            expected_scope['sameReleaseRepair'] = 'not-requested'
        if scope != expected_scope:
            raise ValueError('Original worker scope and completed cleanup must remain intact')
    elif scope_path.exists():
        # The original ARM job has no installation/repair branch or scope file.
        # Its exact skipped steps are checked against the original job listing.
        raise ValueError('Unexpected installation scope for original ARM worker')
    result = read('first-chat-control/result.json')
    ownership = read('first-chat-control/ownership.json')
    command = read('first-chat-control/preparation-command.json')
    inputs = read('producer-inputs.json')
    failed_exit = type(command.get('exitCode')) is int and command['exitCode'] != 0
    timed_out = ('exitCode' in command and command['exitCode'] is None
                 and result.get('errorType') == 'TimeoutError')
    if (inputs.get('producerSource') != source or inputs.get('applicationSource') != application_source
            or candidate.get('source') != application_source
            or (target == 'windows-aarch64' and
                (inputs.get('source') != application_source or inputs.get('target') != target
                 or candidate.get('target') != target or result.get('target') != target))
            or result.get('schemaVersion') != 1 or result.get('status') != 'FAIL'
            or result.get('stage') != 'work-first-chat'
            or result.get('source') != candidate['source']
            or result.get('manifestSha256') != candidate['manifestSha256']
            or result.get('installedAcceptance') != 'not-run' or result.get('publicAcceptance') is not False
            or any(result.get(key) is not True for key in ('jobsSettled', 'rulesRemoved'))
            or result.get('cleanupErrorType') or ownership.get('jobsSettled') is not True
            or command.get('settled') is not True or not (failed_exit or timed_out)):
        raise ValueError('Original worker scope and completed cleanup must remain intact')
    return result


def original_configuration(folder):
    """Carry the original declaration; never substitute the diagnostic checkout's."""
    from collect_consumer_inputs import read_configuration
    inputs = json.loads((folder / 'producer-inputs.json').read_bytes())
    collection = json.loads((folder / 'collection/collection.json').read_bytes())
    digest = inputs.get('configurationSha256')
    if not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('Original configuration needs its producer digest')
    path = folder / 'runtime-configuration.json'
    configuration = read_configuration(path, expected_sha256=digest)
    if collection.get('configuration') != configuration:
        raise ValueError('Original collection and configuration differ')
    return path, digest


def original_application(record, original, *, run_id, attempt, source):
    expected = {'repository': 'microsoft/amplifier-unified', 'revision': source,
                'run_id': str(run_id), 'run_attempt': str(attempt),
                'workflow': '.github/workflows/release.yml', 'status': 'completed', 'conclusion': 'success'}
    if (record != expected or str(original.get('id')) != str(run_id)
            or original.get('run_attempt') != attempt or original.get('head_sha') != source
            or original.get('path') != expected['workflow'] or original.get('status') != 'completed'
            or original.get('conclusion') != 'success'
            or any(original.get(key, {}).get('full_name') != expected['repository']
                   for key in ('repository', 'head_repository'))):
        raise ValueError('Original application run differs from its retained source binding')
    return record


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


def prepare_original(*, run_id, attempt, source, artifact_digest, producer, output,
                     target, application_source, application_run_id, application_attempt):
    """Use the original artifact; never build or relax the publisher's run rule."""
    helpers = load('worker_original_helpers', 'manual_app_handoff_native.py')
    helpers.require_ci()
    # This metadata/download phase runs under setup-python with only packaging.
    # Work/staging modes retain -I and import only their sealed application.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
    sys.path.insert(1, str(Path(__file__).resolve().parents[2]))
    if (not re.fullmatch(r'[1-9][0-9]*', run_id) or type(attempt) is not int or attempt < 1
            or not re.fullmatch(r'[a-f0-9]{40}', source)
            or not re.fullmatch(r'[a-f0-9]{64}', artifact_digest)
            or target not in TARGETS or target != native_target()
            or not re.fullmatch(r'[a-f0-9]{40}', application_source)
            or not re.fullmatch(r'[1-9][0-9]*', application_run_id)
            or type(application_attempt) is not int or application_attempt < 1):
        raise ValueError('Select exact original run, attempt, source and artifact digest')
    output, producer = Path(output).absolute(), Path(producer).resolve(strict=True)
    if output.exists() or subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=producer, text=True).strip() != source:
        raise ValueError('Use a new output and exact original producer checkout')
    from consumer_release_handoff import Github, extract_artifact, qualify_native, WINDOWS_SOURCES
    from windows_consumer_release import verify_packaged
    from amplifier_web.consumer_bundles import stage_archive
    from amplifier_web.app_component_graph import digest as graph_digest
    github = Github()
    base = 'repos/microsoft/amplifier-unified/actions'
    original = github.json(f'{base}/runs/{run_id}/attempts/{attempt}')
    jobs = github.json(f'{base}/runs/{run_id}/attempts/{attempt}/jobs?per_page=100')
    listing = github.json(f'{base}/runs/{run_id}/artifacts?per_page=100')
    artifacts = [row for row in listing.get('artifacts', []) if row.get('name') == 'consumer-host-' + target]
    if listing.get('total_count') != len(listing.get('artifacts', [])) or len(artifacts) != 1:
        raise ValueError('Original artifact listing is incomplete or ambiguous')
    artifact = artifacts[0]
    selection = original_selection(original, jobs, artifact, run_id=run_id, attempt=attempt,
                                   source=source, digest=artifact_digest, target=target)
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
    cleanup = original_cleanup(folder, candidate, source, application_source=application_source, target=target)
    configuration, configuration_digest = original_configuration(folder)
    application = original_application(json.loads((folder / 'application-run.json').read_bytes()),
        github.json(f'{base}/runs/{application_run_id}/attempts/{application_attempt}'),
        run_id=application_run_id, attempt=application_attempt, source=application_source)
    candidate, graph = qualify_native(folder, source=application_source, version=candidate['version'], target=target)
    archive = folder / 'archive' / f'amplifier-unified-{candidate["version"]}-{target}.zip'
    if target == 'windows-x86_64':
        compiler_sources = original_compiler_sources(folder, producer, source, WINDOWS_SOURCES)
        verify_packaged(folder / 'windows-setup', archive, candidate['source'], candidate['version'],
                        archive_sha256=candidate['sha256'], manifest_sha256=candidate['manifestSha256'],
                        script_dir=compiler_sources)
    payload = output / 'payload'
    stage_archive(archive, payload, expected_archive_sha256=candidate['sha256'],
                  expected_sha256=candidate['manifestSha256'], target=target)
    evidence = output / 'evidence'; evidence.mkdir()
    names = ['candidate.json', 'producer-inputs.json', 'application-run.json',
             'runtime-configuration.json', 'collection/collection.json',
             'inputs/materialization.json', 'inputs/wheel-receipts.json', 'inputs/uv.lock',
             f'archive/amplifier-unified-{candidate["version"]}-{target}.manifest.json',
                 'first-chat-control/result.json', 'first-chat-control/preparation-command.json',
             'first-chat-control/ownership.json']
    if target == 'windows-x86_64':
        names += ['windows-acceptance-scope.json', 'windows-setup/windows-defender-scan.json',
                  'windows-setup/windows-consumer-release.json']
    if (folder / 'first-chat/configuration-closure-result.json').is_file():
        names.append('first-chat/configuration-closure-result.json')
    for name in names:
        destination = evidence / name; destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(folder / name, destination)
    result = {'status': 'verified-original', 'scope': 'sealed-worker-only', 'original': selection,
              'version': candidate['version'], 'source': candidate['source'], 'target': target,
              'application': application, 'archive': str(archive),
              'archiveSha256': candidate['sha256'], 'manifestSha256': candidate['manifestSha256'],
              'configuration': str(configuration), 'configurationSha256': configuration_digest,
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
    parser.add_argument('--target', choices=TARGETS)
    parser.add_argument('--application-source')
    parser.add_argument('--application-run-id')
    parser.add_argument('--application-attempt', type=int)
    parser.add_argument('--archive', type=Path)
    parser.add_argument('--archive-sha256')
    parser.add_argument('--stage-generation')
    parser.add_argument('--configuration', type=Path)
    parser.add_argument('--configuration-sha256')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if args.original_run_id:
        if any((args.manifest_sha256, args.archive, args.archive_sha256, args.stage_generation,
                args.configuration, args.configuration_sha256)) or not all((
                args.original_attempt, args.original_source, args.artifact_sha256, args.producer_source,
                args.target, args.application_source, args.application_run_id, args.application_attempt)):
            parser.error('Original qualification requires exact run, attempt, source, digest and producer checkout')
        result = prepare_original(run_id=args.original_run_id, attempt=args.original_attempt,
            source=args.original_source, artifact_digest=args.artifact_sha256,
            producer=args.producer_source, output=args.output, target=args.target,
            application_source=args.application_source, application_run_id=args.application_run_id,
            application_attempt=args.application_attempt)
    else:
        if not all((args.manifest_sha256, args.archive, args.archive_sha256)) or any((
                args.original_attempt, args.original_source, args.artifact_sha256, args.producer_source,
                args.target, args.application_source, args.application_run_id, args.application_attempt)):
            parser.error('Payload qualification requires its manifest, without original-selection arguments')
        if args.stage_generation:
            if args.configuration or args.configuration_sha256:
                parser.error('Configuration proof belongs to the contained first-chat phase')
            result = stage_owned_generation(args.payload, args.manifest_sha256, args.archive,
                                            args.archive_sha256, args.output, args.stage_generation)
        else:
            result = run(args.payload, args.manifest_sha256, args.output,
                         archive=args.archive, archive_sha256=args.archive_sha256,
                         configuration=args.configuration, configuration_sha256=args.configuration_sha256)
    print(json.dumps(result))


if __name__ == '__main__':
    main()
