"""Package-only worker failures must preserve evidence and settle owned effects."""
from contextlib import nullcontext
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest


@pytest.fixture
def subject(tmp_path, monkeypatch, request):
    path = Path(__file__).parent / 'fixtures/consumer_windows_first_chat.py'
    spec = importlib.util.spec_from_file_location('worker_only_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    payload = tmp_path / 'payload'
    python = payload / 'python/python.exe'
    python.parent.mkdir(parents=True)
    python.write_bytes(b'fixture, never executed')
    (python.parent / 'pythonw.exe').write_bytes(b'fixture, never executed')
    target = 'windows-aarch64' if getattr(request, 'param', None) == 'arm64' else 'windows-x86_64'
    manifest = {'source': 'a' * 40, 'target': target, 'version': '1.2.3', 'python': 'python/python.exe'}
    raw = json.dumps(manifest).encode()
    (payload / 'bundle.json').write_bytes(raw)
    output = tmp_path / 'first-chat'
    control = tmp_path / 'first-chat-control'
    native_temp = tmp_path / 'ordinary-user-temp'; native_temp.mkdir()
    calls, mode = [], {'value': 'success'}

    def save(path, value):
        path.write_text(json.dumps(value))

    def require_ci():
        if mode['value'] == 'not-hosted':
            raise AssertionError('hosted Windows required')

    helpers = SimpleNamespace(require_ci=require_ci, save=save,
                              token_user_default_owner=nullcontext,
                              canonical_temp=lambda: native_temp)

    def firewall(action, group, programs=()):
        calls.append((action, group, list(programs)))
        if action == 'add':
            if mode['value'] == 'partial-firewall':
                raise RuntimeError('first rule created, second failed')
            return str(len(programs))
        if mode['value'] == 'cleanup':
            raise RuntimeError('rules remain')

    async def owned_command(argv, root, **options):
        staging = '--stage-generation' in argv
        calls.append(('stage' if staging else 'worker', argv, options))
        assert helpers.evidence() == control
        save(control / 'ownership.json', {'root': str(root), 'jobsSettled': False})
        if not staging and mode['value'] == 'unsettled':
            raise RuntimeError('job close failed')
        save(control / 'ownership.json', {'root': str(root), 'jobsSettled': True})
        save(control / 'preparation-command.json', {'settled': True, 'exitCode': 0})
        if staging:
            from amplifier_web.application_generations import directory
            staged = Path(argv[argv.index('--output') + 1]); staged.mkdir()
            generation = argv[argv.index('--stage-generation') + 1]
            home = staged / 'app'; home.mkdir()
            staged_payload = directory(home, manifest['source'], generation) / 'payload'
            save(staged / 'staged-generation.json', {'home': str(home), 'payload': str(staged_payload),
                 'revision': manifest['source'], 'generation': generation,
                 'manifestSha256': hashlib.sha256(raw).hexdigest(), 'activated': False})
            if mode['value'] == 'stage': raise RuntimeError('staging qualification failed')
            return
        if mode['value'] == 'worker':
            raise RuntimeError('worker exited nonzero')
        if mode['value'] == 'timeout':
            raise TimeoutError('owned tree closed after deadline')
        subject = Path(argv[argv.index('--output') + 1])
        assert subject.parent.parent == native_temp and subject != output
        assert Path(argv[argv.index('--qualified-home') + 1]) == subject.parent / 'app'
        subject.mkdir()
        (subject / 'settings.yaml').write_text('private synthetic connection, not an artifact')
        (subject / 'payload-before.json').write_text('[]')
        (subject / 'payload-after.json').write_text('[]')
        result = {'ok': True, 'externalNetworkBlocked': True, 'workersExited': True,
                  'payloadUnchanged': True, 'source': manifest['source']}
        if mode['value'] == 'partial-proof':
            result['workersExited'] = False
        if mode['value'] == 'wrong-source':
            result['source'] = 'b' * 40
        save(subject / 'first-chat-result.json', result)
        if '--configuration' in argv:
            save(subject / 'configuration-closure-result.json', {
                'ok': mode['value'] != 'closure', 'payloadUnchanged': True, 'dependencyInstallCount': 0,
                'configurationSha256': argv[argv.index('--configuration-sha256') + 1],
                'manifestSha256': hashlib.sha256(raw).hexdigest()})

    helpers.owned_command = owned_command
    native = SimpleNamespace(firewall=firewall)
    monkeypatch.setattr(module, 'load', lambda name, filename: helpers if filename == 'manual_app_handoff_native.py' else native)
    monkeypatch.setattr(module.sys, 'executable', str(python))
    monkeypatch.setattr(module, 'native_target', lambda: target)
    return SimpleNamespace(module=module, payload=payload, digest=hashlib.sha256(raw).hexdigest(),
                           output=output, control=control, calls=calls, mode=mode, native_temp=native_temp)


@pytest.mark.parametrize('subject', [None, 'arm64'], indirect=True)
def test_success_runs_real_fixture_in_owned_job_and_removes_only_its_rule_group(subject):
    s = subject
    result = s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    assert result['status'] == 'PASS'
    assert result['jobsSettled'] and result['rulesRemoved']
    assert result['installedAcceptance'] == 'not-run' and result['publicAcceptance'] is False
    add, stage, worker, remove = s.calls
    assert stage[0] == 'stage' and stage[2]['timeout'] == 480
    assert '--stage-generation' in stage[1]
    assert add[0] == 'add' and remove == ('remove', add[1], [])
    assert add[1].startswith('AmplifierPackaged-') and len(add[2]) == 4
    assert worker[0] == 'worker' and worker[1][1:3] == ['-B', '-I']
    assert Path(worker[1][3]).name == 'consumer_first_chat.py'
    assert worker[1][-2:] == ['--windows-firewall-group', add[1]]
    assert worker[2]['timeout'] == 420
    assert worker[2]['diagnostics'] is True
    assert Path(result['subjectRoot']).parent == s.native_temp
    assert set(result['retainedReceipts']) == {'first-chat-result.json', 'payload-before.json', 'payload-after.json'}
    assert {path.name for path in s.output.iterdir()} == set(result['retainedReceipts'])
    assert not (s.output / 'settings.yaml').exists()
    assert json.loads((s.control / 'result.json').read_text()) == result


def test_worker_refuses_cross_architecture_before_any_owned_effect(subject, monkeypatch):
    s = subject
    monkeypatch.setattr(s.module, 'native_target', lambda: 'windows-aarch64')
    with pytest.raises(ValueError, match='exact sealed Windows payload'):
        s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    assert not s.calls and not s.control.exists() and not s.output.exists()


@pytest.mark.parametrize('problem', [None, 'digest', 'closure'])
def test_bound_configuration_reaches_contained_worker_and_requires_separate_proof(subject, tmp_path, problem):
    s = subject
    path = tmp_path / 'configuration.json'; path.write_text('{"schema_version":1}')
    digest = '0' * 64 if problem == 'digest' else hashlib.sha256(path.read_bytes()).hexdigest()
    if problem == 'closure': s.mode['value'] = 'closure'
    kwargs = dict(archive=s.payload / 'original.zip', archive_sha256='c' * 64,
                  configuration=path, configuration_sha256=digest)
    if problem:
        with pytest.raises((ValueError, RuntimeError)):
            s.module.run(s.payload, s.digest, s.output, **kwargs)
        if problem == 'digest': assert not s.calls and not s.control.exists()
        else: assert json.loads((s.control / 'result.json').read_text())['rulesRemoved'] is True
        return
    result = s.module.run(s.payload, s.digest, s.output, **kwargs)
    worker = next(call for call in s.calls if call[0] == 'worker')
    stage = next(call for call in s.calls if call[0] == 'stage')
    assert worker[1][-4:] == ['--configuration', str(path), '--configuration-sha256', digest]
    assert worker[2]['timeout'] == 720 and stage[2]['timeout'] == 480
    assert worker[2]['diagnostics'] is True
    assert result['configurationSha256'] == digest
    assert 'configuration-closure-result.json' in result['retainedReceipts']


def test_configured_worker_deadline_still_fails_and_settles_owned_effects(subject, tmp_path):
    s = subject
    s.mode['value'] = 'timeout'
    path = tmp_path / 'configuration.json'; path.write_text('{"schema_version":1}')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    with pytest.raises(TimeoutError):
        s.module.run(s.payload, s.digest, s.output,
            archive=s.payload / 'original.zip', archive_sha256='c' * 64,
            configuration=path, configuration_sha256=digest)
    worker = next(call for call in s.calls if call[0] == 'worker')
    assert worker[2]['timeout'] == 720
    result = json.loads((s.control / 'result.json').read_text())
    assert result['status'] == 'FAIL' and result['errorType'] == 'TimeoutError'
    assert result['jobsSettled'] is True and result['rulesRemoved'] is True
    assert 'firstChatPassed' not in result
    assert s.calls[-1] == ('remove', s.calls[0][1], [])


@pytest.mark.parametrize('mode', ['partial-firewall', 'stage', 'worker', 'timeout', 'partial-proof', 'wrong-source'])
def test_failed_or_partial_worker_always_cleans_settled_rules_and_never_passes(subject, mode):
    s = subject; s.mode['value'] = mode
    with pytest.raises((RuntimeError, TimeoutError)):
        s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    result = json.loads((s.control / 'result.json').read_text())
    assert result['status'] == 'FAIL' and result['rulesRemoved'] is True
    assert s.calls[-1] == ('remove', s.calls[0][1], [])
    if mode == 'partial-firewall':
        assert [call[0] for call in s.calls] == ['add', 'remove']


def test_unsettled_tree_keeps_network_containment_and_cannot_report_cleanup(subject):
    s = subject; s.mode['value'] = 'unsettled'
    with pytest.raises(RuntimeError, match='did not settle'):
        s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    result = json.loads((s.control / 'result.json').read_text())
    assert result['status'] == 'FAIL' and result['rulesRemoved'] is False
    assert result['jobsSettled'] is False and 'cleanupErrorType' in result
    assert [call[0] for call in s.calls] == ['add', 'stage', 'worker']
    assert not s.output.exists()


def test_receipt_failure_after_worker_settlement_still_removes_owned_firewall(subject, monkeypatch):
    s = subject
    def refuse(*args):
        raise ValueError('unsafe receipt')
    monkeypatch.setattr(s.module, 'retain_receipts', refuse)
    with pytest.raises(ValueError, match='unsafe receipt'):
        s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    report = json.loads((s.control / 'result.json').read_text())
    assert report['jobsSettled'] and report['rulesRemoved'] and report['status'] == 'FAIL'
    assert s.calls[-1] == ('remove', s.calls[0][1], [])


@pytest.mark.parametrize('kind', ['link', 'oversized'])
def test_receipt_export_refuses_links_and_oversized_results(subject, kind):
    s = subject
    root = s.native_temp / 'owned'; root.mkdir()
    path = root / 'first-chat-result.json'
    if kind == 'link':
        private = root / 'private'; private.write_text('not evidence')
        path.hardlink_to(private)
    else:
        path.write_bytes(b' ' * (1024 * 1024 + 1))
    with pytest.raises(ValueError, match='bounded regular'):
        s.module.retain_receipts(root, s.output)
    assert not s.output.exists()


def test_cleanup_failure_cannot_turn_a_completed_worker_into_pass(subject):
    s = subject; s.mode['value'] = 'cleanup'
    with pytest.raises(RuntimeError, match='rules remain'):
        s.module.run(s.payload, s.digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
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
        s.module.run(s.payload, digest, s.output, archive=s.payload / 'original.zip', archive_sha256='c' * 64)
    assert s.calls == [] and not s.control.exists()
    if refusal == 'existing-output':
        assert (s.output / 'original').read_text() == 'retain'


@pytest.fixture
def original_case(subject):
    source, digest = 'a' * 40, 'b' * 64
    original = {'id': 123, 'run_attempt': 1, 'head_sha': source, 'status': 'completed',
                'conclusion': 'failure', 'path': '.github/workflows/consumer-host-candidates.yml',
                'repository': {'full_name': 'microsoft/amplifier-unified'},
                'head_repository': {'full_name': 'microsoft/amplifier-unified'}}
    steps = [{'name': name, 'conclusion': conclusion} for name, conclusion in [
        ('Materialize native wheels and seal the complete payload', 'success'),
        ('Check the sealed Windows Work worker without installing a service', 'failure'),
        ('Exercise native Windows installation and owned scheduled host', 'skipped'),
        ('Qualify existing classic Setup and retained worker without package-network access', 'skipped')]]
    jobs = {'total_count': 1, 'jobs': [{'name': 'native (windows-x86_64, windows-2025, x64)',
                                    'conclusion': 'failure', 'steps': steps}]}
    artifact = {'id': 456, 'name': 'consumer-host-windows-x86_64', 'expired': False,
                'workflow_run': {'id': 123, 'head_sha': source}, 'digest': 'sha256:' + digest,
                'size_in_bytes': 100}
    return subject.module, original, jobs, artifact, {'run_id': '123', 'attempt': 1,
                                                    'source': source, 'digest': digest}


def test_original_selection_preserves_failure_and_exact_artifact(original_case):
    module, original, jobs, artifact, selected = original_case
    before = copy.deepcopy((original, jobs, artifact))
    result = module.original_selection(original, jobs, artifact, **selected)
    assert result['conclusion'] == 'failure' and result['artifact']['id'] == 456
    assert (original, jobs, artifact) == before


@pytest.mark.parametrize('change', ['attempt', 'source', 'successful-run', 'foreign-repository',
                                  'incomplete-jobs', 'seal-failed', 'other-failure', 'installed-ran',
                                  'artifact-source', 'artifact-digest', 'expired'])
def test_original_selection_refuses_different_or_broader_failures(original_case, change):
    module, original, jobs, artifact, selected = original_case
    if change == 'attempt': original['run_attempt'] = 2
    elif change == 'source': original['head_sha'] = 'c' * 40
    elif change == 'successful-run': original['conclusion'] = 'success'
    elif change == 'foreign-repository': original['head_repository']['full_name'] = 'other/repository'
    elif change == 'incomplete-jobs': jobs['total_count'] = 2
    elif change == 'seal-failed': jobs['jobs'][0]['steps'][0]['conclusion'] = 'failure'
    elif change == 'other-failure': jobs['jobs'][0]['steps'].append({'name': 'other', 'conclusion': 'failure'})
    elif change == 'installed-ran': jobs['jobs'][0]['steps'][2]['conclusion'] = 'success'
    elif change == 'artifact-source': artifact['workflow_run']['head_sha'] = 'c' * 40
    elif change == 'artifact-digest': artifact['digest'] = 'sha256:' + 'c' * 64
    elif change == 'expired': artifact['expired'] = True
    with pytest.raises(ValueError):
        module.original_selection(original, jobs, artifact, **selected)


@pytest.mark.parametrize('change', [None, 'unsettled', 'rules-remain', 'wrong-manifest',
                                  'wrong-source', 'wrong-scope', 'cleanup-error', 'child-succeeded',
                                  'timeout', 'null-exit', 'missing-exit', 'timeout-unsettled',
                                  'timeout-rules', 'timeout-command', 'timeout-stage'])
def test_original_cleanup_is_required_before_any_worker(subject, change):
    folder = subject.output; folder.mkdir()
    candidate = {'source': 'a' * 40, 'manifestSha256': 'b' * 64}
    records = {
        'windows-acceptance-scope.json': {'schemaVersion': 1, 'installedAcceptance': 'not-requested',
                                        'firstChatScope': 'sealed-payload', 'publicAcceptance': False},
        'producer-inputs.json': {'producerSource': 'a' * 40, 'applicationSource': 'a' * 40},
        'first-chat-control/ownership.json': {'jobsSettled': True},
        'first-chat-control/preparation-command.json': {'settled': True, 'exitCode': 1},
        'first-chat-control/result.json': {'schemaVersion': 1, 'status': 'FAIL', 'stage': 'work-first-chat',
            'source': 'a' * 40, 'manifestSha256': 'b' * 64, 'installedAcceptance': 'not-run',
            'publicAcceptance': False, 'jobsSettled': True, 'rulesRemoved': True}}
    result = records['first-chat-control/result.json']
    if change == 'unsettled': records['first-chat-control/ownership.json']['jobsSettled'] = False
    elif change == 'rules-remain': result['rulesRemoved'] = False
    elif change == 'wrong-manifest': result['manifestSha256'] = 'c' * 64
    elif change == 'wrong-source': records['producer-inputs.json']['applicationSource'] = 'c' * 40
    elif change == 'wrong-scope': records['windows-acceptance-scope.json']['installedAcceptance'] = 'requested'
    elif change == 'cleanup-error': result['cleanupErrorType'] = 'RuntimeError'
    elif change == 'child-succeeded': records['first-chat-control/preparation-command.json']['exitCode'] = 0
    if change in {'timeout', 'null-exit', 'missing-exit', 'timeout-unsettled',
                  'timeout-rules', 'timeout-command', 'timeout-stage'}:
        command = records['first-chat-control/preparation-command.json']
        command['exitCode'] = None
        if change != 'null-exit': result['errorType'] = 'TimeoutError'
        if change == 'missing-exit': del command['exitCode']
        elif change == 'timeout-unsettled': records['first-chat-control/ownership.json']['jobsSettled'] = False
        elif change == 'timeout-rules': result['rulesRemoved'] = False
        elif change == 'timeout-command': command['settled'] = False
        elif change == 'timeout-stage': result['stage'] = 'stage-owned-generation'
    for name, value in records.items():
        path = folder / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(json.dumps(value))
    if change not in {None, 'timeout'}:
        with pytest.raises(ValueError): subject.module.original_cleanup(folder, candidate, 'a' * 40)
    else:
        assert subject.module.original_cleanup(folder, candidate, 'a' * 40) == result


@pytest.fixture
def compiler_case(subject, tmp_path):
    producer = tmp_path / 'producer'
    scripts = producer / 'scripts'; scripts.mkdir(parents=True)
    name, raw = 'compile.py', b'first line\nsecond line\n'
    (scripts / name).write_bytes(raw)
    subprocess.run(['git', 'init', '-q', str(producer)], check=True)
    subprocess.run(['git', '-C', str(producer), '-c', 'core.autocrlf=false',
                    'add', 'scripts/compile.py'], check=True)
    subprocess.run(['git', '-C', str(producer), '-c', 'user.name=Fixture',
                    '-c', 'user.email=fixture@example.invalid', '-c', 'commit.gpgsign=false',
                    'commit', '-qm', 'Pinned compiler'], check=True)
    source = subprocess.check_output(['git', '-C', str(producer), 'rev-parse', 'HEAD'], text=True).strip()
    folder = tmp_path / 'original'; directory = folder / 'producer-scripts'; directory.mkdir(parents=True)
    (directory / name).write_bytes(raw)
    row = {'file': name, 'path': 'scripts/' + name, 'bytes': len(raw),
           'sha256': hashlib.sha256(raw).hexdigest(),
           'gitBlob': hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()}
    receipt = {'schema': 1, 'source': source, 'directory': 'producer-scripts', 'files': [row]}
    (folder / 'producer-scripts.json').write_text(json.dumps(receipt))
    return SimpleNamespace(module=subject.module, producer=producer, folder=folder,
                           directory=directory, source=source, name=name, raw=raw, receipt=receipt)


def test_original_compiler_proof_uses_git_bytes_despite_windows_checkout_conversion(compiler_case):
    s = compiler_case
    checkout = s.producer / 'scripts' / s.name
    checkout.write_bytes(s.raw.replace(b'\n', b'\r\n'))
    assert checkout.read_bytes() != (s.directory / s.name).read_bytes()
    assert s.module.original_compiler_sources(s.folder, s.producer, s.source, [s.name]) == s.directory
    assert (s.directory / s.name).read_bytes() == s.raw


@pytest.mark.parametrize('change', ['retained-crlf', 'retained-content', 'receipt-hash',
                                  'receipt-blob', 'receipt-source'])
def test_original_compiler_proof_refuses_changed_retained_bytes_or_identity(compiler_case, change):
    s = compiler_case
    if change == 'retained-crlf':
        (s.directory / s.name).write_bytes(s.raw.replace(b'\n', b'\r\n'))
    elif change == 'retained-content':
        (s.directory / s.name).write_bytes(s.raw + b'changed\n')
    elif change == 'receipt-hash': s.receipt['files'][0]['sha256'] = '0' * 64
    elif change == 'receipt-blob': s.receipt['files'][0]['gitBlob'] = '0' * 40
    else: s.receipt['source'] = '0' * 40
    (s.folder / 'producer-scripts.json').write_text(json.dumps(s.receipt))
    with pytest.raises(ValueError, match='Original compiler source'):
        s.module.original_compiler_sources(s.folder, s.producer, s.source, [s.name])


@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64'])
def test_original_selection_binds_native_runner_and_target(original_case, target):
    module, original, jobs, artifact, selected = original_case
    runner, arch = module.TARGETS[target]
    jobs['jobs'][0]['name'] = f'native ({target}, {runner}, {arch})'
    artifact['name'] = 'consumer-host-' + target
    assert module.original_selection(original, jobs, artifact, target=target, **selected)['target'] == target
    artifact['name'] = 'consumer-host-' + ('windows-x86_64' if target.endswith('aarch64') else 'windows-aarch64')
    with pytest.raises(ValueError, match='artifact identity'):
        module.original_selection(original, jobs, artifact, target=target, **selected)


@pytest.mark.parametrize('fault', [None, 'source', 'run', 'attempt', 'failed', 'foreign'])
def test_original_application_is_independent_and_exact(subject, fault):
    source = 'c' * 40
    record = {'repository': 'microsoft/amplifier-unified', 'revision': source,
              'run_id': '123', 'run_attempt': '1', 'workflow': '.github/workflows/release.yml',
              'status': 'completed', 'conclusion': 'success'}
    original = {'id': 123, 'run_attempt': 1, 'head_sha': source, 'path': record['workflow'],
                'status': 'completed', 'conclusion': 'success',
                'repository': {'full_name': record['repository']},
                'head_repository': {'full_name': record['repository']}}
    before = copy.deepcopy(record)
    if fault == 'source': record['revision'] = 'a' * 40
    elif fault == 'run': original['id'] = 124
    elif fault == 'attempt': original['run_attempt'] = 2
    elif fault == 'failed': original['conclusion'] = 'failure'
    elif fault == 'foreign': original['head_repository']['full_name'] = 'other/project'
    if fault:
        with pytest.raises(ValueError, match='application run'):
            subject.module.original_application(record, original, run_id='123', attempt=1, source=source)
    else:
        assert subject.module.original_application(record, original, run_id='123', attempt=1, source=source) == before
        assert record == before


@pytest.mark.parametrize('fault', [None, 'producer', 'application', 'target', 'scope', 'rules', 'timeout'])
def test_original_arm_cleanup_binds_distinct_producer_and_application(subject, fault):
    folder = subject.output; folder.mkdir()
    producer, source, digest = 'a' * 40, 'c' * 40, 'b' * 64
    candidate = {'source': source, 'manifestSha256': digest, 'target': 'windows-aarch64'}
    records = {
        'producer-inputs.json': {'producerSource': producer, 'applicationSource': source,
                                'source': source, 'target': 'windows-aarch64'},
        'first-chat-control/ownership.json': {'jobsSettled': True},
        'first-chat-control/preparation-command.json': {'settled': True, 'exitCode': 1},
        'first-chat-control/result.json': {'schemaVersion': 1, 'status': 'FAIL', 'stage': 'work-first-chat',
            'source': source, 'target': 'windows-aarch64', 'manifestSha256': digest,
            'installedAcceptance': 'not-run', 'publicAcceptance': False, 'jobsSettled': True, 'rulesRemoved': True}}
    if fault == 'producer': records['producer-inputs.json']['producerSource'] = source
    elif fault == 'application': records['producer-inputs.json']['applicationSource'] = producer
    elif fault == 'target': records['first-chat-control/result.json']['target'] = 'windows-x86_64'
    elif fault == 'scope': records['windows-acceptance-scope.json'] = {}
    elif fault == 'rules': records['first-chat-control/result.json']['rulesRemoved'] = False
    elif fault == 'timeout':
        records['first-chat-control/result.json']['errorType'] = 'TimeoutError'
        records['first-chat-control/preparation-command.json']['exitCode'] = None
    for name, row in records.items():
        path = folder / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(json.dumps(row))
    if fault not in {None, 'timeout'}:
        with pytest.raises(ValueError):
            subject.module.original_cleanup(folder, candidate, producer, application_source=source, target='windows-aarch64')
    else:
        assert subject.module.original_cleanup(folder, candidate, producer, application_source=source,
                                              target='windows-aarch64') == records['first-chat-control/result.json']


@pytest.mark.parametrize('fault', [None, 'unbound', 'changed', 'collection', 'missing'])
def test_original_configuration_binds_retained_declaration_not_diagnostic_source(subject, monkeypatch, fault):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / 'scripts'))
    folder = subject.output; folder.mkdir()
    (folder / 'collection').mkdir()
    # Deliberately distinct from the checkout's declaration: the original owns it.
    configuration = {'schema_version': 1, 'profiles': ['work'], 'behaviors': [],
                     'providers': [{'module': 'provider-openai',
                                    'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main'}]}
    path = folder / 'runtime-configuration.json'; path.write_text(json.dumps(configuration))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    inputs = {'configurationSha256': None if fault == 'unbound' else digest}
    collection = {'configuration': copy.deepcopy(configuration)}
    if fault == 'collection': collection['configuration']['profiles'] = ['anchors']
    (folder / 'producer-inputs.json').write_text(json.dumps(inputs))
    (folder / 'collection/collection.json').write_text(json.dumps(collection))
    if fault == 'changed': path.write_text('{}')
    elif fault == 'missing': path.unlink()
    if fault:
        with pytest.raises((ValueError, OSError)):
            subject.module.original_configuration(folder)
    else:
        assert subject.module.original_configuration(folder) == (path, digest)
        assert json.loads(path.read_text()) == configuration


def test_staging_uses_real_owner_proof_without_activation_or_receipt_fabrication(subject, tmp_path, monkeypatch):
    # Reuse the canonical staging test's small archive and synthetic *probe*,
    # leaving stage_candidate, its private writers and packaged_binding real.
    import ast
    from contextlib import contextmanager
    from test_consumer_updates import payload, fake_runner, SOURCE, TARGET
    from amplifier_web import consumer_runtime, updates, windows_files
    from amplifier_web import execution_suspension, application_generations
    archive, delivery, rows = payload(tmp_path / 'archive')
    original = consumer_runtime.load_runtime(tmp_path / 'archive/input', expected_sha256=delivery['manifestSha256'])
    runner, calls = fake_runner(rows)
    monkeypatch.setattr(updates, 'process', runner)
    monkeypatch.setattr(subject.module, 'native_target', lambda: TARGET)
    monkeypatch.setattr(subject.module.sys, 'executable', str(original.python))
    @contextmanager
    def directory(path, *, owned_root, create):
        assert path == owned_root or path.parent == owned_root
        path.mkdir()
        yield
    monkeypatch.setattr(windows_files, 'directory', directory)
    root = subject.native_temp / ('sealed-work-' + 'd' * 32)
    result = subject.module.stage_owned_generation(original.folder, delivery['manifestSha256'], archive,
                                                   delivery['sha256'], root, 'e' * 32)
    home, staged = root / 'app', Path(result['payload'])
    assert len(calls) == 2 and result['activated'] is False
    assert application_generations.active(home) is None
    actual = consumer_runtime.load_runtime(staged, expected_sha256=delivery['manifestSha256'])
    assert execution_suspension.packaged_binding(home, actual)['kind'] == 'packaged'
    with pytest.raises(ValueError, match='another installation'):
        execution_suspension.packaged_binding(tmp_path / 'foreign-home', actual)
    # The generic first-chat reader uses precisely that staged home, refusing a
    # forged/foreign home before session creation without weakening the owner.
    path = Path(__file__).parent / 'fixtures/consumer_first_chat.py'
    tree = ast.parse(path.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'qualified_home')
    scope = {'sys': SimpleNamespace(platform='win32')}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), 'exec'), scope)
    assert scope['qualified_home'](home, staged, delivery['manifestSha256'], root / 'work') == home
    with pytest.raises(ValueError, match='owned Windows qualification home'):
        scope['qualified_home'](home, staged, delivery['manifestSha256'], tmp_path / 'foreign/work')


def test_retained_workflow_selects_native_architecture_and_never_rebuilds():
    import yaml
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / '.github/workflows/consumer-windows-acceptance.yml').read_text())
    job = workflow['jobs']['native']
    assert 'windows-11-arm' in job['runs-on'] and 'windows-2025' in job['runs-on']
    setup = next(row for row in job['steps'] if str(row.get('uses', '')).startswith('actions/setup-python@'))
    assert "'arm64'" in setup['with']['architecture'] and "'x64'" in setup['with']['architecture']
    stage = next(row for row in job['steps'] if row.get('name') == 'Verify and stage the unchanged original package')
    for option in ('--target', '--application-source', '--application-run-id', '--application-attempt'):
        assert option in stage['run']
    worker = next(row for row in job['steps'] if row.get('name') == 'Observe the isolated worker with bounded sanitized diagnostics')
    assert '--archive $selection.archive' in worker['run']
    assert '--configuration $selection.configuration' in worker['run']
    assert '--configuration-sha256 $selection.configurationSha256' in worker['run']
    upload = next(row for row in job['steps'] if str(row.get('uses', '')).startswith('actions/upload-artifact@'))
    assert 'first-chat/configuration-closure-result.json' in upload['with']['path']
    assert 'first-chat/first-chat-result.json' in upload['with']['path']
    assert 'build_consumer_candidate' not in str(workflow) and 'uv sync' not in str(workflow)
