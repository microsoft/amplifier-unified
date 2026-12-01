"""A corrected Setup keeps the original host identity and never rebuilds it."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('windows_setup_candidate_test', ROOT / 'scripts/build_windows_setup_candidate.py')
subject = importlib.util.module_from_spec(spec)
spec.loader.exec_module(subject)
APP = 'a' * 40
OLD = 'b' * 40
NEW = 'c' * 40
VERSION = '1.2.3'


@pytest.fixture
def trial(tmp_path, monkeypatch):
    original = tmp_path / 'original'; original.mkdir()
    archive = original / 'archive' / f'amplifier-unified-{VERSION}-windows-x86_64.zip'
    archive.parent.mkdir()
    archive.write_bytes(b'original sealed payload; never rewritten')
    manifest = archive.with_suffix('.manifest.json'); manifest.write_text('original manifest')
    scripts = original / 'producer-scripts'; scripts.mkdir()
    rows, files = [], {}
    for name in subject.handoff.WINDOWS_SOURCES:
        raw = ('original source ' + name).encode()
        (scripts / name).write_bytes(raw)
        sha = hashlib.sha256(raw).hexdigest()
        git = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
        rows.append({'file': name, 'path': 'scripts/' + name, 'gitBlob': git, 'sha256': sha, 'bytes': len(raw)})
        files[name] = {'gitSha': git, 'sha256': sha}
    (original / 'producer-scripts.json').write_text(json.dumps(
        {'schema': 1, 'source': OLD, 'directory': 'producer-scripts', 'files': rows}))
    (original / 'windows-setup').mkdir()
    (original / 'first-chat-control').mkdir()
    (original / 'first-chat-control/result.json').write_text('original successful worker receipt')
    candidate = {'source': APP, 'version': VERSION, 'target': subject.TARGET,
                 'sha256': subject.handoff.sha(archive), 'manifestSha256': subject.handoff.sha(manifest)}
    proof = {'repository': subject.handoff.UNIFIED, 'source': OLD, 'runId': '101', 'attempt': 1,
             'workflow': '.github/workflows/consumer-host-candidates.yml', 'artifact': 'consumer-host-windows-x86_64',
             'artifactId': 123, 'transportSha256': 'd' * 64}
    calls, mode = [], {'value': ''}

    class Github:
        def artifact(self, repository, chosen, *, workflows, name, destination):
            calls.append(('original', chosen.copy()))
            assert repository == subject.handoff.UNIFIED and workflows == ['consumer-host-candidates.yml']
            assert name == 'consumer-host-windows-x86_64'
            shutil.copytree(original, destination)
            return copy.deepcopy(proof)

        def source_files(self, chosen, destination):
            calls.append(('original-sources', chosen.copy()))
            shutil.copytree(scripts, destination)
            return {'repository': subject.handoff.UNIFIED, 'source': OLD, 'files': copy.deepcopy(files)}

    def qualify(folder, *, source, version, target):
        calls.append(('graph', source, version, target))
        assert source == APP and version == VERSION and target == subject.TARGET
        return copy.deepcopy(candidate), ['unchanged complete graph']

    def verify(directory, path, source, version, *, archive_sha256, manifest_sha256, script_dir):
        calls.append(('verify-original', script_dir))
        assert directory.name == 'windows-setup' and source == APP and version == VERSION
        assert path.read_bytes() == archive.read_bytes()
        assert script_dir.name == 'compiler-sources' and (script_dir / 'windows_bootstrap_native.cs').exists()
        if mode['value'] == 'original-scan':
            raise ValueError('Original scan did not verify')

    def retain(output):
        calls.append(('retain-new', str(output)))
        (output / 'producer-scripts').mkdir()
        value = {'source': NEW if mode['value'] != 'new-source' else OLD}
        (output / 'producer-scripts.json').write_text(json.dumps(value))
        return value

    def build(path, source, version, output, **hashes):
        calls.append(('compile-setup-only', source, version, hashes))
        if mode['value'] == 'new-scan':
            output.mkdir()
            (output / 'windows-defender-scan.json').write_text('original failure retained')
            raise ValueError('Corrected Setup scan failed')
        output.mkdir()
        for name in subject.handoff.windows_setup_files(version):
            item = output / name
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_text('new qualified Setup: ' + name)
        if mode['value'] == 'payload-mutation':
            path.write_bytes(b'changed')

    def native_checks(argv, *, check, timeout):
        calls.append(('native-checks', argv))
        assert argv[0:3] == [subject.sys.executable, '-B', '-I']
        assert Path(argv[3]) == ROOT / 'tests/fixtures/windows_setup_native.py'
        assert check and timeout == 180 + 900 + 60
        root = Path(argv[argv.index('--root') + 1])
        receipt = Path(argv[argv.index('--receipt') + 1])
        checked_archive = Path(argv[argv.index('--archive') + 1])
        assert root.parent.name == 'new-setup-original'
        assert receipt.name == 'native-checks.json' and receipt.parent.name == 'new-setup'
        assert checked_archive.read_bytes() == archive.read_bytes()
        assert argv[argv.index('--archive-sha256') + 1] == candidate['sha256']
        value = {'schema': 1, 'ok': mode['value'] not in {'native-exit', 'native-proof'},
                 'originalArchive': {'sha256': candidate['sha256'], 'bytes': checked_archive.stat().st_size,
                                     'executed': False, 'unchanged': True},
                 'native': {'cleanup': True, 'archive': {'original': {'cleanup': True, 'executed': False}}}}
        if mode['value'] == 'native-other-archive': value['originalArchive']['sha256'] = 'e' * 64
        elif mode['value'] == 'native-no-original': value.pop('originalArchive')
        elif mode['value'] == 'native-original-changed': value['originalArchive']['unchanged'] = False
        elif mode['value'] == 'native-cleanup': value['native']['cleanup'] = False
        elif mode['value'] == 'native-original-cleanup': value['native']['archive']['original']['cleanup'] = False
        elif mode['value'] == 'native-executed': value['native']['archive']['original']['executed'] = True
        if mode['value'] != 'native-missing':
            receipt.write_text(json.dumps(value))
        if mode['value'] == 'native-exit':
            raise subprocess.CalledProcessError(1, argv)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subject.handoff, 'qualify_native', qualify)
    monkeypatch.setattr(subject.native, 'verify_packaged', verify)
    monkeypatch.setattr(subject.native, 'build_packaged', build)
    monkeypatch.setattr(subject, 'retain_windows_producer_scripts', retain)
    monkeypatch.setattr(subject.subprocess, 'run', native_checks)
    arguments = {'host': {'source': OLD, 'runId': '101', 'attempt': 1},
                 'host_artifact_sha256': proof['transportSha256'], 'source': APP, 'version': VERSION,
                 'archive_sha256': candidate['sha256'], 'manifest_sha256': candidate['manifestSha256'],
                 'producer': {'repository': subject.handoff.UNIFIED, 'source': NEW, 'runId': '202', 'attempt': 1},
                 'output': tmp_path / 'new-setup', 'github': Github()}
    return SimpleNamespace(arguments=arguments, original=original, proof=proof, candidate=candidate,
                           calls=calls, mode=mode, rows=rows)


def test_setup_only_records_distinct_producer_and_preserves_original_payload_and_evidence(trial):
    before = {str(path.relative_to(trial.original)): path.read_bytes()
              for path in trial.original.rglob('*') if path.is_file()}
    result = subject.compose(**trial.arguments)
    assert result['source'] == APP and result['producer']['source'] == NEW
    assert result['originalHost'] == trial.proof and result['archiveUnchanged'] is True
    assert result['archive'] == {'name': f'amplifier-unified-{VERSION}-windows-x86_64.zip',
                                 'sha256': trial.candidate['sha256'],
                                 'manifestSha256': trial.candidate['manifestSha256']}
    assert set(result['setupFiles']) == {*subject.handoff.windows_names(VERSION), 'amplifier-unified.exe',
                                        subject.native.COMMAND_SOURCE, 'windows-defender-scan.json'}
    output = trial.arguments['output']
    assert json.loads((output / subject.REPORT).read_bytes()) == result
    assert subject.handoff.verify_windows_setup_receipt(output / subject.REPORT, output / 'windows-setup',
        setup=trial.arguments['producer'], original_host=trial.proof,
        host={**trial.candidate, 'archive': result['archive']['name']}, source=APP, version=VERSION) == result
    assert not list(output.rglob('*.zip'))
    assert not (output / 'candidate.json').exists() and not (output / 'first-chat-control').exists()
    assert before == {str(path.relative_to(trial.original)): path.read_bytes()
                      for path in trial.original.rglob('*') if path.is_file()}
    assert [call[0] for call in trial.calls] == ['original', 'graph', 'original-sources',
                                               'verify-original', 'retain-new', 'native-checks', 'compile-setup-only']


@pytest.mark.parametrize('change', ['transport', 'archive', 'manifest', 'compiler-source', 'compiler-bytes',
                                    'original-scan', 'new-source'])
def test_mismatched_original_or_producer_refused_before_compilation(trial, change):
    if change == 'transport': trial.arguments['host_artifact_sha256'] = 'e' * 64
    elif change == 'archive': trial.arguments['archive_sha256'] = 'e' * 64
    elif change == 'manifest': trial.arguments['manifest_sha256'] = 'e' * 64
    elif change in {'compiler-source', 'compiler-bytes'}:
        path = trial.original / 'producer-scripts.json'
        value = json.loads(path.read_bytes())
        if change == 'compiler-source': value['source'] = NEW
        else: value['files'][0]['sha256'] = 'e' * 64
        path.write_text(json.dumps(value))
    else: trial.mode['value'] = change
    with pytest.raises(ValueError):
        subject.compose(**trial.arguments)
    assert 'compile-setup-only' not in [call[0] for call in trial.calls]
    assert not (trial.arguments['output'] / subject.REPORT).exists()


@pytest.mark.parametrize('change', ['new-scan', 'payload-mutation'])
def test_failed_scan_or_changed_payload_never_emits_success_receipt(trial, change):
    trial.mode['value'] = change
    with pytest.raises(ValueError):
        subject.compose(**trial.arguments)
    assert not (trial.arguments['output'] / subject.REPORT).exists()
    if change == 'new-scan':
        assert (trial.arguments['output'] / 'windows-setup' / 'windows-defender-scan.json').exists()


@pytest.mark.parametrize('change', ['native-exit', 'native-proof', 'native-missing', 'native-other-archive',
    'native-no-original', 'native-original-changed', 'native-cleanup', 'native-original-cleanup', 'native-executed'])
def test_failed_or_missing_native_archive_check_blocks_setup_compilation(trial, change):
    trial.mode['value'] = change
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        subject.compose(**trial.arguments)
    assert 'compile-setup-only' not in [call[0] for call in trial.calls]
    assert not (trial.arguments['output'] / subject.REPORT).exists()


def test_existing_output_is_never_reused_or_overwritten(trial):
    trial.arguments['output'].mkdir()
    marker = trial.arguments['output'] / 'original-failure'; marker.write_text('retain')
    with pytest.raises(FileExistsError):
        subject.compose(**trial.arguments)
    assert not trial.calls and marker.read_text() == 'retain'


@pytest.mark.parametrize('dirty,head', [('', NEW), (' M scripts/windows_bootstrap_native.cs', NEW), ('', OLD)])
def test_producer_requires_exact_clean_source(monkeypatch, dirty, head):
    monkeypatch.setattr(subject.subprocess, 'check_output', lambda args, **_: dirty if 'status' in args else head + '\n')
    if dirty or head != NEW:
        with pytest.raises(ValueError, match='clean exact'):
            subject.producer_identity(NEW, '202', 1)
    else:
        assert subject.producer_identity(NEW, '202', 1)['source'] == NEW


def test_workflow_only_composes_setup_and_exports_its_finite_outputs():
    workflow = yaml.safe_load((ROOT / '.github/workflows/consumer-windows-setup.yml').read_text())
    assert workflow['permissions'] == {'contents': 'read', 'actions': 'read'}
    job = workflow['jobs']['setup']
    assert job['runs-on'] == 'windows-2025'
    assert job['timeout-minutes'] * 60 >= subject.NATIVE_CHECK_TIMEOUT + 30 + 120 + 180 + 120 + 3 * 600 + 2 * 30
    commands = '\n'.join(step.get('run', '') for step in job['steps'])
    assert 'build_windows_setup_candidate.py' in commands
    assert 'build_consumer_candidate.py' not in commands and 'publish' not in commands
    upload = job['steps'][-1]
    assert upload['if'] == 'always()' and upload['with']['name'] == 'consumer-windows-setup'
    assert 'windows-setup-candidate-original' not in upload['with']['path']
    assert 'windows-setup-candidate.json' in upload['with']['path']
    assert 'native-checks.json' in upload['with']['path']
