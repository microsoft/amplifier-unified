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
    'test_consumer_update_inventory.py', 'test_consumer_channel_runtime.py', 'test_update_report.py',
    'test_update_current_health.py', 'test_update_current_operation.py', 'test_update_health_setup_record.py',
    'test_update_health_first_install.py', 'test_effective_behavior_updates.py', 'test_update_sequence.py',
    'test_update_new_installation.py', 'test_consumer_updates.py',
]
STATUS_BASELINE = [
    'test_consumer_update_inventory.py::test_channel_base_and_custom_source_have_independent_inventory',
    'test_consumer_update_inventory.py::test_channel_health_proves_base_without_qualifying_extensions_or_old_workers',
]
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


def pytest_group(name, selectors, *, python=sys.executable, packaged=False):
    storage(name)
    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONDONTWRITEBYTECODE': '1',
           'UNIFIED_RUNTIME_PYTHON': str(python)}
    env.pop('PYTHONPATH', None)
    # Source tests and helper modules stay outside the immutable payload. In the
    # packaged baseline, append (never prepend) prepared pytest dependencies;
    # application/provider imports must still originate from the public payload.
    code = 'import sys;sys.path.insert(0,sys.argv.pop(1));'
    if packaged:
        code += 'sys.path.append(sys.argv.pop(1));'
        code += ('from pathlib import Path;import amplifier_web;'
                 'assert Path(amplifier_web.__file__).resolve().is_relative_to(Path(sys.prefix));'
                 'print("Packaged baseline import:",amplifier_web.__file__,flush=True);')
    else:
        code += 'sys.path.insert(0,sys.argv.pop(1));'
    code += 'import pytest;raise SystemExit(pytest.main(sys.argv[1:]))'
    dependency_path = str(Path(sys.prefix) / 'lib/python3.13/site-packages') if packaged else str(ROOT)
    return run(name, [str(python), '-B', '-I', '-c', code, str(ROOT / 'tests'), dependency_path,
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
    for name, filename in (('application', 'application.zip'), ('runtime', 'runtime.zip'), ('manifest', 'manifest.json')):
        download(public / filename, PUBLIC[name])
    public_manifest = json.loads((public / 'manifest.json').read_bytes())
    runtime_input = public_manifest['composition']['runtimeInputSha256']
    save('public-inputs.json', {'recipe': PUBLIC, 'runtimeInputSha256': runtime_input, 'runtimeRebuilt': False})
    # Two complete staged payloads and one copied runtime archive coexist. Use
    # their selected inventories rather than increasing a tmpfs quota blindly.
    with zipfile.ZipFile(public / 'runtime.zip') as archive:
        entries = archive.infolist()
        expanded = sum(row.file_size for row in entries)
    storage('composition', required_bytes=2 * expanded + PUBLIC['runtime']['size'] + 512 * 1024**2,
            required_inodes=2 * len(entries) + 10000)
    staged = {}
    for label in ('public', 'candidate'):
        folder, recipe = public, PUBLIC
        if label == 'candidate':
            folder = WORK / label; folder.mkdir()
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
        home = WORK / (label + '-home'); home.mkdir(mode=0o700)
        qualified = asyncio.run(consumer_updates.stage_candidate(home, folder, delivery=delivery,
            revision=recipe['revision'], version=recipe['version'], target=recipe['target']))
        runtime = consumer_updates.selected_runtime(qualified['folder'], qualified)
        staged[label] = {'home': home, 'runtime': runtime, 'qualified': qualified}
        save(label + '-qualification.json', qualified)
    assert facts(public / 'runtime.zip') == {k: PUBLIC['runtime'][k] for k in ('sha256', 'size')}
    return staged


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
    save('prepared-runtime.json', {'python': sys.executable, 'version': sys.version, 'contract': contract,
        'sourcePolicyVersion': SOURCE_RESOLUTION_POLICY_VERSION,
        'packages': {d.metadata['Name']: d.version for d in metadata.distributions()}})
    outcome = {'passed': False, 'results': {}, 'native': 'unrun'}
    save('comparison.json', outcome)
    # Independent source groups finish even if another group has known failures.
    for name, selectors in (('status-source', STATUS_TESTS), ('runtime-source', RUNTIME_TESTS)):
        outcome['results'][name] = result(name, pytest_group(name, selectors))
        save('comparison.json', outcome)
    staged = compose_candidates(contract)
    public = staged['public']['runtime']
    outcome['results']['status-baseline'] = result('status-baseline',
        pytest_group('status-baseline', STATUS_BASELINE, python=public.python, packaged=True))
    save('comparison.json', outcome)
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
    baseline = outcome['results']['status-baseline']
    assert baseline == {'exit': 1, 'cases': 5, 'failure': 5, 'error': 0, 'skipped': 0}, baseline
    for name in ('status-source', 'runtime-source'):
        passed(outcome['results'][name])
    outcome['passed'] = True
    save('comparison.json', outcome)


if __name__ == '__main__':
    main()
