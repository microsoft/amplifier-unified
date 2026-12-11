"""One hosted guest: source regressions plus genuine reused packaged-runtime proof.

This is not a release producer. Candidate recipe URLs are deliberately unpublished
qualification identities; no publisher, channel activation or live host is used.
"""
from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path('/workspace')
OUT = Path('/artifacts')
WORK = ROOT / '.runtime-isolation'
RELEASE = 'https://github.com/microsoft/amplifier-unified/releases/download/'
PUBLIC = {
    'schemaVersion': 1, 'kind': 'amplifier-release', 'version': '0.142.17',
    'revision': '2e2288044074b9f3f2a16f8b28da4ae7398aa01f', 'sequence': 63,
    'target': 'linux-x86_64',
    'application': {'url': RELEASE + 'v0.142.17/amplifier-application-0.142.17.zip',
                    'sha256': '4e1c5ed0bb619c4f00d2187aad70774ab8c2bd8e252b19f358f95d82104c299d', 'size': 11500976},
    'runtime': {'url': RELEASE + 'v0.142.10/amplifier-runtime-0.142.10-linux-x86_64.zip',
                'sha256': 'ac4a95c94f662a65047c369b484a182e8b55c67f257b87d9236666e3b429b21d', 'size': 513035825},
    'manifest': {'url': RELEASE + 'v0.142.17/amplifier-composed-0.142.17-linux-x86_64.manifest.json',
                 'sha256': '579af68c9f64505a981eed9113ef1a86b831d114072fa0f03066810b7dace13a', 'size': 6001420},
}
STATUS_TESTS = [
    'test_consumer_update_inventory.py', 'test_consumer_channel_runtime.py',
]
REUSED_STATUS_TESTS = [
    'test_update_report.py',
    'test_update_current_health.py', 'test_update_current_operation.py', 'test_update_health_setup_record.py',
    'test_update_health_first_install.py', 'test_effective_behavior_updates.py', 'test_update_sequence.py',
    'test_update_new_installation.py', 'test_consumer_updates.py',
]
REUSED_EVIDENCE = {
    'run': 48631603331, 'candidate': '6948a6fcae6ecb1133bf63c77c56c2d252e1db24',
    'artifactTarSha256': '6c75ae64ceb3f7c33d5711df1ea0e314687295902beb123559592211e1af8dad',
    'unaffectedStatusPasses': 580, 'publicBaselineExpectedFailures': 5,
    'unchangedStatusInputSha256': '6d797582d89aaf37a69f8c1658df7f2d4b51c7e8fb323404bdde543f5f1dcd0b',
    'basis': 'Original independently inspected JUnit, not tests executed by this attempt. '
             'Recheck changed content/channel boundary; retain unrelated status and original public baseline.',
}
SOURCE_EVIDENCE = {
    'run': 48634187557, 'candidate': '3c23f73dc0066b20905ebe44fb2612d48f5520a4',
    'artifactTarSha256': '729f02d201af1bc88532644c16ae1bef76969cb0d93da71ebfde9d80d43c2a43',
    'runtimePasses': 371, 'boundaryPasses': 110, 'skipped': 0,
    'inputCount': 2149,
    'inputSha256': '44d6f0c631c417c80c2c101f77342654f60909f358a602b54410c4062144a81e',
}
# The shared channel tests occur once in STATUS_TESTS, not in both groups.
RUNTIME_TESTS = ['test_runtime_preparation.py', 'test_consumer_runtime.py', 'test_execution_suspension.py',
                 'test_packaged_execution_suspension.py', 'test_host_children_suspension.py',
                 'test_runtime_controls.py', 'test_session_fork.py']


def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, sort_keys=True, default=str) + '\n')


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def facts(path):
    return {'sha256': digest(path), 'size': Path(path).stat().st_size}


def storage(name, *, required_bytes=512 * 1024**2, required_inodes=10000):
    rows = {}
    mounts = Path('/proc/self/mountinfo').read_text().splitlines()
    for label, path in (('workspace', WORK), ('tmpfs', Path('/tmp'))):
        info = os.statvfs(path)
        matches = [line for line in mounts if str(path).startswith(line.split()[4].rstrip('/') + '/')
                   or str(path) == line.split()[4]]
        rows[label] = {'device': path.stat().st_dev, 'freeBytes': info.f_bavail * info.f_frsize,
                       'totalBytes': info.f_blocks * info.f_frsize, 'freeInodes': info.f_favail,
                       'totalInodes': info.f_files,
                       'mount': max(matches, key=lambda line: len(line.split()[4]), default=None)}
    save(name + '-storage.json', {'filesystems': rows, 'requiredBytes': required_bytes,
                                  'requiredInodes': required_inodes})
    assert rows['workspace']['freeBytes'] >= required_bytes, 'Insufficient workspace disk for selected check'
    assert not rows['workspace']['totalInodes'] or rows['workspace']['freeInodes'] >= required_inodes


def run(name, args, *, env=None, cwd=ROOT, check=True, timeout=600):
    with (OUT / (name + '.log')).open('x') as log:
        result = subprocess.run(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, timeout=timeout)
    print(name, result.returncode, flush=True)
    if check and result.returncode:
        raise RuntimeError(f'{name} failed; retained original log')
    return result.returncode


def download(path, artifact):
    """One exact public read, no credentials or automatic replay after failure."""
    assert artifact['url'].startswith(RELEASE)
    total = 0
    checksum = hashlib.sha256()
    with urllib.request.urlopen(artifact['url'], timeout=90) as source, path.open('xb') as target:
        for block in iter(lambda: source.read(1024 * 1024), b''):
            total += len(block)
            assert total <= artifact['size'], 'Public input exceeded its selected size'
            checksum.update(block)
            target.write(block)
    assert total == artifact['size'] and checksum.hexdigest() == artifact['sha256'], 'Public input identity mismatch'


def test_rows(name):
    return list(ET.parse(OUT / (name + '.xml')).getroot().iter('testcase'))


def result(name, code):
    rows = test_rows(name)
    return {'exit': code, 'cases': len(rows),
            **{k: sum(r.find(k) is not None for r in rows) for k in ('failure', 'error', 'skipped')}}


def passed(value):
    assert value['cases'] and value['exit'] == 0 and not any(value[k] for k in ('failure', 'error', 'skipped')), value


def pytest_group(name, selectors):
    storage(name)
    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONDONTWRITEBYTECODE': '1',
           'UNIFIED_RUNTIME_PYTHON': sys.executable}
    env.pop('PYTHONPATH', None)
    # Source tests and helper modules stay outside the immutable payload.
    code = 'import sys;sys.path.insert(0,sys.argv.pop(1));sys.path.insert(0,sys.argv.pop(1));'
    code += 'import pytest;raise SystemExit(pytest.main(sys.argv[1:]))'
    return run(name, [sys.executable, '-B', '-I', '-c', code, str(ROOT / 'tests'), str(ROOT),
        '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider', '-o', 'asyncio_mode=auto',
        '--rootdir=' + str(ROOT), '--basetemp=' + str(WORK / (name + '-tmp')), '-v', '--tb=short', '-ra',
        '--junitxml=' + str(OUT / (name + '.xml')), *[str(ROOT / 'tests' / s) for s in selectors]],
        env=env, check=False, timeout=900)


def compose_candidates(contract):
    from amplifier_web import consumer_composition as composition, consumer_updates

    inputs = ROOT / 'native-test-inputs'
    selected = json.loads((inputs / 'candidate.json').read_bytes())
    assert selected['published'] is False and selected['revision'] == contract['source']['sourceHead']
    wheel = inputs / selected['wheel']['name']
    assert facts(wheel) == {k: selected['wheel'][k] for k in ('sha256', 'size')}
    with zipfile.ZipFile(wheel) as archive:
        stamp = json.loads(archive.read('amplifier_web/release-source.json'))
        assert stamp == {'schema': 1, 'repository': 'microsoft/amplifier-unified',
                         'revision': selected['revision'], 'version': selected['version']}
        for name in ('consumer_runtime', 'runtime', 'runtime_preparation', 'runtime_controls', 'execution_suspension',
                     'host/session', 'update_sequence', 'update_health', 'update_report', 'updates'):
            member = 'amplifier_web/' + name + '.py'
            assert archive.read(member) == (ROOT / member).read_bytes()
    save('candidate-input.json', selected)
    public = WORK / 'public'; public.mkdir()
    for name, filename in (('runtime', 'runtime.zip'), ('manifest', 'manifest.json')):
        download(public / filename, PUBLIC[name])
    public_manifest = json.loads((public / 'manifest.json').read_bytes())
    runtime_input = public_manifest['composition']['runtimeInputSha256']
    save('public-inputs.json', {'recipe': PUBLIC, 'runtimeInputSha256': runtime_input, 'runtimeRebuilt': False})
    # One complete staged payload and one copied runtime archive coexist. Use
    # their selected inventories rather than increasing a tmpfs quota blindly.
    with zipfile.ZipFile(public / 'runtime.zip') as archive:
        entries = archive.infolist()
        expanded = sum(row.file_size for row in entries)
    storage('composition', required_bytes=expanded + PUBLIC['runtime']['size'] + 512 * 1024**2,
            required_inodes=len(entries) + 10000)
    folder = WORK / 'candidate'; folder.mkdir()
    # Copy the already-hash-verified archive. The ordinary artifact
    # reader requires a regular single-link file; never relax it.
    shutil.copyfile(public / 'runtime.zip', folder / 'runtime.zip')
    composition.package_application(wheel, folder / 'application.zip',
                                    version=selected['version'], revision=selected['revision'])
    composition.write_manifest(folder / 'application.zip', folder / 'runtime.zip', folder / 'manifest.json',
                               expected_runtime_inputs=runtime_input)
    qualifier = RELEASE + 'qualification-' + selected['revision'] + '/'
    recipe = {**PUBLIC, 'revision': selected['revision'], 'version': selected['version'],
              'application': {'url': qualifier + 'application.zip', **facts(folder / 'application.zip')},
              'manifest': {'url': qualifier + 'manifest.json', **facts(folder / 'manifest.json')}}
    # These two addresses identify LOCAL TEST bytes only; never fetched,
    # published, activated or represented as the original public assets.
    save('candidate-test-recipe.json', {'published': False, 'recipe': recipe})
    delivery = {'kind': 'composed', 'recipe': recipe, 'target': recipe['target'],
                'manifestSha256': recipe['manifest']['sha256']}
    home = WORK / 'candidate-home'; home.mkdir(mode=0o700)
    qualified = asyncio.run(consumer_updates.stage_candidate(home, folder, delivery=delivery,
        revision=recipe['revision'], version=recipe['version'], target=recipe['target']))
    runtime = consumer_updates.selected_runtime(qualified['folder'], qualified)
    save('candidate-qualification.json', qualified)
    assert facts(public / 'runtime.zip') == {k: PUBLIC['runtime'][k] for k in ('sha256', 'size')}
    return {'candidate': {'home': home, 'runtime': runtime, 'qualified': qualified}}


def main():
    assert sys.prefix == '/opt/unified-prepared/venv' and os.getuid() == 65534
    assert not any(os.environ.get(k) for k in ('GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'))
    assert not WORK.exists() and not (OUT / 'comparison.json').exists(), 'Inspect the original attempt; do not replay'
    WORK.mkdir(mode=0o700)
    # The prepared guest's /tmp is a small bounded tmpfs. Ordinary suites create
    # many private fixtures; keep their temp files on this owned writable disk,
    # not in the immutable runtime and not in the retained artifact selection.
    temporary = WORK / 'tmp'
    temporary.mkdir(mode=0o700)
    os.environ['TMPDIR'] = str(temporary)
    import tempfile
    tempfile.tempdir = str(temporary)
    storage('before')
    contract = json.loads(Path(os.environ['AMPLIFIER_TEST_CONTRACT']).read_bytes())
    sys.path.insert(0, str(ROOT))
    from amplifier_foundation.sources.policy import SOURCE_RESOLUTION_POLICY_VERSION
    assert SOURCE_RESOLUTION_POLICY_VERSION == 2, 'Real Foundation policy v2 is required; no patched version constant'
    reuse_paths = ['tests/' + name for name in REUSED_STATUS_TESTS] + [
        'amplifier_web/' + name + '.py' for name in ('update_sequence', 'update_health', 'update_report', 'updates')]
    reuse_inputs = {name: digest(ROOT / name) for name in reuse_paths}
    assert hashlib.sha256(json.dumps(reuse_inputs, sort_keys=True).encode()).hexdigest() == (
        REUSED_EVIDENCE['unchangedStatusInputSha256']), 'Reassess prior status proof after changed inputs'
    save('reused-status-inputs.json', {'files': reuse_inputs, 'evidence': REUSED_EVIDENCE})
    save('prepared-runtime.json', {'python': sys.executable, 'version': sys.version, 'contract': contract,
        'sourcePolicyVersion': SOURCE_RESOLUTION_POLICY_VERSION,
        'packages': {d.metadata['Name']: d.version for d in metadata.distributions()}})
    outcome = {'passed': False, 'results': {}, 'native': 'unrun', 'reused': REUSED_EVIDENCE}
    save('comparison.json', outcome)
    # A native-fixture repair does not change passing source tests. Bind all
    # product/test Python inputs and dependency declarations, excluding only this
    # orchestration entry and the separately exercised native fixture. If any
    # source input changes, execute the maintained groups rather than reuse them.
    excluded = {'tests/fixtures/runtime_isolation_packaged.py',
                'tests/fixtures/runtime_isolation_dtu_probe.py'}
    source_paths = [path for folder in ('amplifier_web', 'tests')
                    for path in (ROOT / folder).rglob('*.py')
                    if path.relative_to(ROOT).as_posix() not in excluded]
    source_paths += [ROOT / name for name in ('pyproject.toml', 'uv.lock')]
    source_inputs = {path.relative_to(ROOT).as_posix(): digest(path) for path in source_paths}
    # 3daa adds only this one parameterized oracle after the byte-identical old
    # test file. Retain the old tests' witness, but always execute the added 14.
    oracle_file = 'tests/test_consumer_runtime.py'
    oracle_append = source_inputs[oracle_file] == (
        'b13d3ae821b77dc052fde9b17bfb544b6af81b3a95896cf4bd8e8a21aa406c6b')
    if oracle_append:
        prefix = (ROOT / oracle_file).read_bytes()[:35610]
        assert hashlib.sha256(prefix).hexdigest() == (
            'a87f88c4e596ad9eaabf286ad75a526ef6876eaeaf500c5c9182900c0f3526dc')
        source_inputs[oracle_file] = hashlib.sha256(prefix).hexdigest()
    source_hash = hashlib.sha256(json.dumps(source_inputs, sort_keys=True).encode()).hexdigest()
    reuse_source = (len(source_inputs) == SOURCE_EVIDENCE['inputCount']
                    and source_hash == SOURCE_EVIDENCE['inputSha256'])
    save('source-check-inputs.json', {'count': len(source_inputs), 'sha256': source_hash,
                                     'reused': reuse_source, 'priorEvidence': SOURCE_EVIDENCE})
    if reuse_source:
        outcome['reusedSourceChecks'] = SOURCE_EVIDENCE
        if oracle_append:
            outcome['results']['provider-oracle'] = result('provider-oracle', pytest_group(
                'provider-oracle', ['test_consumer_runtime.py::test_native_provider_witness_requires_mounted_selected_implementation']))
    else:
        # Independent source groups finish even if another group has failures.
        for name, selectors in (('status-source', STATUS_TESTS), ('runtime-source', RUNTIME_TESTS)):
            outcome['results'][name] = result(name, pytest_group(name, selectors))
            save('comparison.json', outcome)
    save('comparison.json', outcome)
    staged = compose_candidates(contract)
    # Runtime writer provides this maintained stdlib entry accepting the exact
    # real staged home/payload. Its absence is a prerequisite failure, not skip.
    probe = ROOT / 'tests/fixtures/runtime_isolation_packaged.py'
    assert probe.is_file(), 'Await the runtime owner native fixture before dispatch'
    candidate = staged['candidate']
    runtime = candidate['runtime']
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'VIRTUAL_ENV')}
    env.update(runtime.environment())
    storage('packaged-native')
    code = run('packaged-native', [str(runtime.python), '-B', '-I', str(probe),
        '--home', str(candidate['home']), '--payload', str(runtime.folder),
        '--manifest-sha256', runtime.sha256, '--output', str(OUT / 'packaged-native.json')],
        env=env, timeout=900, check=False)
    native = json.loads((OUT / 'packaged-native.json').read_bytes())
    outcome['native'] = 'passed' if code == 0 and native.get('passed') is True else 'failed'
    save('comparison.json', outcome)
    assert outcome['native'] == 'passed', native
    for value in outcome['results'].values():
        passed(value)
    outcome['passed'] = True
    save('comparison.json', outcome)


if __name__ == '__main__':
    main()
