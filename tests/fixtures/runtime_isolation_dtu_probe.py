"""One hosted guest: finite source checks and freshly built complete-ZIP proof.

This is not a release producer. Candidate recipe URLs are deliberately unpublished
qualification identities; no publisher, channel activation or live host is used.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path('/workspace')
OUT = Path('/artifacts')
WORK = ROOT / '.runtime-isolation'
RELEASE = 'https://github.com/microsoft/amplifier-unified/releases/download/'
SOURCE_GROUPS = {
    'harness-source': ['test_prepared_native_checks.py'],
    'changed-source': ['test_consumer_worker_selection.py', 'test_consumer_channel_runtime.py',
                       'test_consumer_update_inventory.py', 'test_consumer_runtime.py'],
    'preparation-source': ['test_runtime_preparation.py', 'test_consumer_updates.py',
                           'test_consumer_composition.py', 'test_provider_probe.py', 'test_runtime_retention.py'],
    'suspension-source': ['test_execution_suspension.py', 'test_packaged_execution_suspension.py',
                          'test_host_children_suspension.py'],
    'health-source': ['test_update_sequence.py', 'test_update_current_health.py',
                     'test_update_current_operation.py', 'test_update_health_setup_record.py',
                     'test_update_health_first_install.py', 'test_update_report.py'],
}
GEMINI = 'git+https://github.com/microsoft/amplifier-module-provider-gemini@main'
NEW_GEMINI = '8aa7e5abd87d075f45b47e9a87f1c5de123765eb'
OLD_GEMINI = '7e4ff59595d05f89bf7d909cf870c794b86bf344'
STREAMING = '0dcf2d172c09e549e8d3cae4e71801f3ff0cd3e4'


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


def test_rows(name):
    return list(ET.parse(OUT / (name + '.xml')).getroot().iter('testcase'))


def result(name, code):
    rows = test_rows(name)
    return {'exit': code, 'cases': len(rows),
            **{k: sum(r.find(k) is not None for r in rows) for k in ('failure', 'error', 'skipped')}}


def passed(value):
    assert value['cases'] and value['exit'] == 0 and not any(value[k] for k in ('failure', 'error', 'skipped')), value


def pytest_group(name, selectors, *, product=ROOT):
    storage(name)
    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1', 'PYTHONDONTWRITEBYTECODE': '1',
           'UNIFIED_RUNTIME_PYTHON': sys.executable}
    env.pop('PYTHONPATH', None)
    # Source tests and helper modules stay outside the immutable payload.
    code = 'import sys;sys.path.insert(0,sys.argv.pop(1));sys.path.insert(0,sys.argv.pop(1));'
    code += 'import pytest;raise SystemExit(pytest.main(sys.argv[1:]))'
    return run(name, [sys.executable, '-B', '-I', '-c', code, str(ROOT / 'tests'), str(product),
        '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider', '-o', 'asyncio_mode=auto',
        '--rootdir=' + str(ROOT), '--basetemp=' + str(WORK / (name + '-tmp')), '-v', '--tb=short', '-ra',
        '--junitxml=' + str(OUT / (name + '.xml')), *[str(ROOT / 'tests' / s) for s in selectors]],
        env=env, check=False, timeout=900)


def baseline_source(transfer):
    """Six expected regression reds against the exact original app wheel."""
    app = transfer['baseline']
    target = WORK / 'baseline-source-tests'; target.mkdir()
    with zipfile.ZipFile(ROOT / 'native-test-inputs/baseline' / app['wheel']['name']) as archive:
        # Exact verified wheel, extracted unchanged for source-test imports only.
        assert all(not Path(n).is_absolute() and '..' not in Path(n).parts for n in archive.namelist())
        archive.extractall(target)
    selectors = [
        'test_consumer_runtime.py::test_complete_runtime_reader_rejects_any_malformed_present_composition',
        'test_consumer_update_inventory.py::test_four_included_sources_have_their_installed_commits_and_no_missing_environment',
        'test_consumer_worker_selection.py::test_standard_profile_allows_provider_settings_without_installation[composed]',
    ]
    code = pytest_group('baseline-source', selectors, product=target)
    rows = test_rows('baseline-source')
    expected = ('test_complete_runtime_reader_rejects_any_malformed_present_composition',
                'test_four_included_sources_have_their_installed_commits_and_no_missing_environment')
    summary = result('baseline-source', code)
    summary['expectedRegressionFailures'] = 6
    summary['expectedControlPasses'] = 1
    assert code == 1 and len(rows) == 7 and summary['failure'] == 6
    assert not summary['error'] and not summary['skipped']
    assert all((row.find('failure') is not None) == row.get('name', '').startswith(expected) for row in rows)
    summary['expectedDifferenceVerified'] = True
    return summary


def reusable_source_checks():
    """Reuse the original terminal results only with matching source inputs."""
    excluded = {
        'tests/test_prepared_native_checks.py', 'tests/test_gemini_media_dtu_native.py',
        'tests/test_runtime_isolation_dtu_native.py', 'tests/fixtures/runtime_isolation_dtu_probe.py',
    }
    paths = sorted([*(ROOT / 'amplifier_web').rglob('*.py'), *(ROOT / 'tests').rglob('*.py'),
                    ROOT / 'pyproject.toml', ROOT / 'uv.lock'])
    inputs = {p.relative_to(ROOT).as_posix(): digest(p) for p in paths
              if p.relative_to(ROOT).as_posix() not in excluded
              and '.venv' not in p.parts and '__pycache__' not in p.parts}
    checksum = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    matches = len(inputs) == 2156 and checksum == '0ead5bee2d4eb1ec16682f5f63c0409a47290f63d14f9dd6cb6d9196c3fd925c'
    evidence = {'run': 48862523312, 'attempt': 1, 'source': '70055d7e5439e937db1edfa58667eba9931aa940',
                'artifact': 16564287682, 'originalRun': 'failed at collector cache ENOSPC; native unrun',
                'inputCount': len(inputs), 'inputSha256': checksum, 'matches': matches}
    save('source-reuse-binding.json', evidence)
    return evidence if matches else None


def build_cache_environment():
    """Keep acquisition caches off the prepared guest's bounded /tmp tmpfs."""
    directories = {name: WORK / name for name in ('build-home', 'cache')}
    for path in directories.values():
        path.mkdir(mode=0o700)
    os.environ.update(HOME=str(directories['build-home']), XDG_CACHE_HOME=str(directories['cache']),
                      UV_CACHE_DIR=str(directories['cache'] / 'uv'),
                      PIP_CACHE_DIR=str(directories['cache'] / 'pip'))
    # materialize_consumer_inputs strips UV_/PIP_ overrides but retains HOME and
    # XDG_CACHE_HOME, so its own sanitized child environment stays on this disk.
    storage('build-cache')
    save('build-cache-environment.json', {key: os.environ[key] for key in
         ('HOME', 'XDG_CACHE_HOME', 'UV_CACHE_DIR', 'PIP_CACHE_DIR', 'TMPDIR')})


def authored_inputs(contract):
    """Portable TEST choices, not a fabricated resolved/qualified graph.

    native-test-inputs/authored.json:
      schema=1; baseline=full app commit; sources=[{uri,revision,reason}];
      packages={distribution: exact PEP508 requirement}; bootstrap=[name==version].
    Every authored Git base must appear in sources. packages supplements the
    root lock before real uv resolution; it is never called installed evidence.
    """
    from collect_consumer_inputs import validate_overrides
    from packaging.requirements import Requirement
    inputs = ROOT / 'native-test-inputs'
    transfer = json.loads((inputs / 'transfer.json').read_bytes())
    assert digest(inputs / 'authored.json') == transfer['authoredSha256']
    selected = json.loads((inputs / 'authored.json').read_bytes())
    assert set(selected) == {'schema', 'baseline', 'sources', 'packages', 'bootstrap', 'engines'}
    assert selected['schema'] == 1
    # A committed fixture cannot contain its own future commit ID. The outer
    # owner binds the clean candidate HEAD and the guest source contract joins it.
    selected['candidate'] = transfer['candidate']['revision']
    assert selected['candidate'] == contract['source']['sourceHead']
    assert selected['baseline'] == 'd8d8f638b4b6443d276f34a8b9563c4cdfb62937'
    overrides = validate_overrides(selected['sources'])
    assert overrides[GEMINI]['revision'] == NEW_GEMINI
    assert selected['bootstrap'] and all(re.fullmatch(r'[a-z0-9-]+==[A-Za-z0-9.+]+', p)
                                        for p in selected['bootstrap'])
    for name, value in selected['packages'].items():
        req = Requirement(value)
        assert req.name == name and (req.url and re.search(r'@[a-f0-9]{40}(?:#|$)', req.url)
                                    or re.fullmatch(r'==[A-Za-z0-9.+]+', str(req.specifier)))
    assert selected['packages']['amplifier-module-loop-streaming'].endswith('@' + STREAMING)
    assert selected['packages']['amplifier-core'] == 'amplifier-core==2.0.2'
    assert selected['packages']['google-genai'] == 'google-genai==2.34.0'
    assert selected['packages']['amplifier-module-provider-gemini'].endswith('@' + NEW_GEMINI)
    for name, revision in {
        'amplifier-foundation': '471378ae5c49fe67e2d7422456e656e9acd5f954',
        'amplifier-module-context-managed': '8dd863ef73b1687717c8e0bd69e66a3acb40982a',
        'amplifier-module-loop-live': 'f4667005efb8a647c2e2de1dcc7e482f6af0d8fd',
        'amplifier-module-provider-github-copilot': '7dd2ad858c4d5aab1edcef23f5f0adf1d97b692c',
    }.items():
        from collect_consumer_inputs import source_parts
        assert source_parts(Requirement(selected['packages'][name]).url)[2] == revision
    assert selected['packages']['microsoft-copilot-sdk'] == 'microsoft-copilot-sdk==2.0.6'
    for label in ('baseline', 'candidate'):
        app = transfer[label]
        assert app['revision'] == selected[label] and app['published'] is False
        folder = inputs / label
        for key in ('wheel', 'application'):
            assert facts(folder / app[key]['name']) == {k: app[key][k] for k in ('sha256', 'size')}
        with zipfile.ZipFile(folder / app['wheel']['name']) as archive:
            assert json.loads(archive.read('amplifier_web/release-source.json')) == {
                'schema': 1, 'repository': 'microsoft/amplifier-unified',
                'revision': app['revision'], 'version': app['version']}
            if label == 'candidate':
                for name in ('runtime.py', 'consumer_runtime.py', 'update_sequence.py', 'update_health.py',
                             'runtime_deps/pyproject.toml'):
                    member = 'amplifier_web/' + name
                    assert archive.read(member) == (ROOT / member).read_bytes()
    save('authored-inputs.json', {'selection': selected, 'transfer': transfer,
                                'meaning': 'finite TEST graph; not release parity or installed proof'})
    return selected, transfer


def public_engines(selected):
    """Compose an exact public reference unchanged; reuse only its engine input."""
    from amplifier_web.consumer_composition import compose, validate_recipe
    from package_consumer_host import inventory
    choice = selected['engines']
    recipe = validate_recipe(choice['recipe'], target='linux-x86_64')
    folder = WORK / 'published-engine-reference'
    folder.mkdir()
    for key in ('application', 'runtime', 'manifest'):
        artifact = recipe[key]
        path = folder / (key + ('.json' if key == 'manifest' else '.zip'))
        checksum, count = hashlib.sha256(), 0
        # Exact public GET only; no release lookup, credentials, or replay.
        with urllib.request.urlopen(artifact['url'], timeout=90) as response, path.open('xb') as stream:
            for block in iter(lambda: response.read(1024 * 1024), b''):
                count += len(block)
                assert count <= artifact['size']
                checksum.update(block); stream.write(block)
        assert count == artifact['size'] and checksum.hexdigest() == artifact['sha256']
    with zipfile.ZipFile(folder / 'runtime.zip') as archive:
        expanded = sum(row.file_size for row in archive.infolist())
        count = len(archive.infolist())
    storage('published-engine-reference', required_bytes=expanded + 1024**3, required_inodes=count + 10000)
    reference = folder / 'payload'
    compose(folder / 'application.zip', folder / 'runtime.zip', folder / 'manifest.json', reference, recipe=recipe)
    manifest = json.loads((reference / 'bundle.json').read_bytes())
    assert 'composition' in manifest and digest(reference / 'bundle.json') == recipe['manifest']['sha256']
    prefix, receipt = reference / 'runtime/sandbox', reference / 'runtime/sandbox-build.json'
    assert facts(receipt) == choice['receipt']
    proof = json.loads(receipt.read_bytes())
    assert proof['selectionSha256'] == choice['selectionSha256']
    assert digest(ROOT / 'components/sandbox-engines.source.json') == choice['selectionSha256']
    rows = inventory(prefix)
    assert len(rows) == 46
    assert proof['status'] == 'built' and proof['target'] == 'linux-x86_64'
    assert proof['inventory'] == [
        {'path': row['path'], 'sha256': row['sha256'], 'bytes': row['size'], 'executable': row['mode'] == 0o755}
        for row in rows]
    selection = json.loads((ROOT / 'components/sandbox-engines.source.json').read_bytes())
    assert [{k: r[k] for k in ('name', 'version', 'url', 'archiveSha256')} for r in proof['sources']] == [
        {k: r[k] for k in ('name', 'version', 'url')} | {'archiveSha256': r['sha256']}
        for r in selection['sources'] if 'linux' in r['platforms']]
    assert re.fullmatch('[a-f0-9]{64}', proof['producerSha256'])
    save('published-engine-input.json', {'recipe': recipe, 'receipt': facts(receipt),
        'inventory': rows, 'selectionSha256': choice['selectionSha256'], 'referenceCompositionPreserved': True,
        'engineBytesReused': True, 'applicationBytesReused': False})
    return {'prefix': prefix, 'receipt': receipt, 'reference': reference, 'sha256': recipe['manifest']['sha256']}


def resolve_collector(selected, transfer):
    """Prepare a new owned resolver; never modify /opt/unified-prepared/venv."""
    from build_consumer_candidate import collector_project, application_wheel
    from amplifier_web import app_component_graph
    from amplifier_web.runtime_environment import toml_value
    project = WORK / 'host-resolution'
    project.mkdir()
    wheel = application_wheel(ROOT / 'native-test-inputs/candidate', selected['candidate'])
    # Capture the actual prepared graph, not a graph manufactured from lock rows.
    graph = app_component_graph.validate_graph(app_component_graph.installed_graph())
    save('prepared-host-graph.json', {'resolved': graph, 'graphSha256': app_component_graph.digest(graph)})
    config = tomllib.loads(collector_project(wheel, graph, seed_lock=ROOT / 'uv.lock'))
    uv = config['tool']['uv']
    from packaging.requirements import Requirement
    choices = {Requirement(value).name: value for value in uv['override-dependencies']}
    choices.update(selected['packages'])
    uv['override-dependencies'] = list(choices.values())
    # Existing source declarations would otherwise conflict with explicit Git
    # requirements. These are TEST project edits, not production policy edits.
    for name in selected['packages']:
        uv.get('sources', {}).pop(name, None)
    config['project']['dependencies'] += list(selected['packages'].values())
    (project / 'pyproject.toml').write_text('\n'.join(json.dumps(k) + '=' + toml_value(v)
                                                  for k, v in config.items()) + '\n')
    shutil.copyfile(ROOT / 'uv.lock', project / 'uv.lock')
    run('collector-lock', ['uv', 'lock', '--project', str(project), '--python', sys.executable])
    run('collector-sync', ['uv', 'sync', '--locked', '--no-dev', '--no-install-project',
                           '--no-editable', '--project', str(project), '--python', sys.executable])
    python = project / '.venv/bin/python'
    observed = capture_collector(project, python, 'collector-graph')
    by_name = {row['name']: row for row in observed['resolved']}
    for name, requirement in selected['packages'].items():
        req = Requirement(requirement)
        row = by_name[name]
        if req.url:
            from collect_consumer_inputs import source_parts
            _, repository, revision, sub = source_parts(req.url)
            assert (row['url'].removesuffix('.git'), row['revision'], row.get('subdirectory', '')) == (
                repository.removesuffix('.git'), revision, sub)
        else:
            assert req.specifier.contains(row['version'])
    save('actual-collector-graph.json', {**observed, 'project': facts(project / 'pyproject.toml'),
                                      'lock': facts(project / 'uv.lock'),
        'changesFromPrepared': [row for row in observed['resolved']
                                if row not in graph],
        'removedFromPrepared': [row for row in graph if row not in observed['resolved']]})
    return project, python


def capture_collector(project, python, name):
    code = """import hashlib,importlib,importlib.metadata,json,sys
from pathlib import Path
from amplifier_web.app_component_graph import installed_graph,validate_graph,digest,requirements
g=validate_graph(installed_graph())
p=Path(sys.argv[1])
imports=[]
for name in ('amplifier_core','amplifier_foundation','amplifier_module_loop_streaming',
             'amplifier_module_loop_live','amplifier_module_context_managed',
             'amplifier_module_provider_openai','amplifier_module_provider_gemini','google.genai'):
 module=importlib.import_module(name)
 origin=Path(module.__file__).resolve()
 assert origin.is_relative_to(Path(sys.prefix).resolve()), (name,str(origin))
 imports.append({'module':name,'origin':str(origin),'currentFileSha256':hashlib.sha256(origin.read_bytes()).hexdigest(),
                 'importedBytesVerified':False})
(p/'resolution.json').write_text(json.dumps({'ok':True,'resolved':g,'graphSha256':digest(g),'imports':imports,
                                           'scope':'actual TEST collector metadata and imports, not release qualification'}))
(p/'qualified-overrides.txt').write_text(requirements(g))
"""
    run(name, [str(python), '-B', '-I', '-c', code, str(project)])
    return json.loads((project / 'resolution.json').read_bytes())


def collect_and_materialize(selected, app, project, python):
    from collect_consumer_inputs import freeze_sources, prepare_project
    from materialize_consumer_inputs import materialize
    from build_consumer_candidate import common_application, application_wheel
    folder = WORK / ('producer-' + app['label'])
    folder.mkdir()
    distributions = ROOT / 'native-test-inputs' / app['label']
    wheel = application_wheel(distributions, app['revision'])
    common = common_application(distributions, wheel, app['revision'])
    configuration = {'schema_version': 1, 'profiles': ['work'], 'providers': [
        {'module': 'provider-gemini', 'source': GEMINI},
        {'module': 'provider-openai', 'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main'}],
        'behaviors': []}
    (folder / 'configuration.json').write_text(json.dumps(configuration))
    (folder / 'source-overrides.json').write_text(json.dumps(selected['sources']))
    shared_seed = project / 'uv.lock'
    collector_project_path = project
    # Baseline collection must import the baseline app, not a candidate source
    # overlay. A second disposable collector is allowed; common wheels/cache may
    # be reused by uv, but original qualification records are never relabelled.
    if app['label'] == 'baseline':
        from amplifier_web.runtime_environment import toml_value
        from packaging.requirements import Requirement
        graph = json.loads((project / 'resolution.json').read_bytes())['resolved']
        baseline = folder / 'collector'; baseline.mkdir()
        # Same TEST roots/overrides, including Gemini, not merely the worker
        # manifest's smaller roots. Only the app wheel changes here.
        config = tomllib.loads((project / 'pyproject.toml').read_text())
        config['project']['dependencies'] = [
            'amplifier-unified @ ' + wheel.path.as_uri() if Requirement(value).name == 'amplifier-unified' else value
            for value in config['project']['dependencies']]
        (baseline / 'pyproject.toml').write_text('\n'.join(json.dumps(k) + '=' + toml_value(v)
                                                       for k, v in config.items()) + '\n')
        shutil.copyfile(project / 'uv.lock', baseline / 'uv.lock')
        run('baseline-collector-lock', ['uv', 'lock', '--project', str(baseline), '--python', sys.executable])
        run('baseline-collector-sync', ['uv', 'sync', '--locked', '--no-dev', '--no-install-project',
                                      '--project', str(baseline), '--python', sys.executable])
        python = baseline / '.venv/bin/python'
        collector_project_path = baseline
        actual = capture_collector(baseline, python, 'baseline-collector-graph')
        # Assert equality from actual installed observations, never borrow the
        # candidate's receipt merely because the intended overrides match.
        assert actual['resolved'] == graph
        save('actual-baseline-collector-graph.json', actual)
    run(app['label'] + '-collection', [str(python), '-B', '-I', str(ROOT / 'scripts/collect_consumer_inputs.py'),
        'collect', '--app-wheel', str(wheel.path), '--source', app['revision'], '--target', 'linux-x86_64',
        '--configuration', str(folder / 'configuration.json'), '--source-overrides', str(folder / 'source-overrides.json'),
        '--frozen', '--output', str(folder / 'collection')], timeout=900)
    collection = folder / 'collection/collection.json'
    frozen = freeze_sources(json.loads(collection.read_bytes()))
    (folder / 'frozen-sources.json').write_text(json.dumps(frozen))
    shutil.copyfile(collector_project_path / 'uv.lock', folder / 'runtime-seed.lock')
    receipt = {'applicationSource': app['revision'], 'producerSource': selected['candidate'],
               'appWheelSha256': digest(wheel.path), 'commonApplication': facts(common),
               'hostGraphSha256': json.loads((collector_project_path / 'resolution.json').read_bytes())['graphSha256'],
               'collectorLockSha256': digest(collector_project_path / 'uv.lock'),
               'sharedSeedSha256': digest(shared_seed),
               'configurationSha256': digest(folder / 'configuration.json'),
               'runtimeLockSha256': digest(folder / 'runtime-seed.lock'),
               'collectedFrozenSourcesSha256': digest(folder / 'frozen-sources.json'),
               'collectionSha256': digest(collection), 'testOnly': True}
    (folder / 'producer-inputs.json').write_text(json.dumps(receipt, indent=2))
    save(app['label'] + '-producer-inputs.json', receipt)
    closure = folder / 'closure'
    prepare_project(collection=collection, seed_lock=folder / 'runtime-seed.lock',
                    output=closure, bootstrap=selected['bootstrap'])
    # Each collection is consumed once; no second collect merely for a stamp.
    materialize(project=closure, output=folder / 'inputs', resolve=True)
    save(app['label'] + '-materialization.json', json.loads((folder / 'inputs/materialization.json').read_bytes()))
    return folder, wheel


def build_complete(selected, app, folder, wheel, engines):
    from package_consumer_host import build
    from package_consumer_archive import seal
    from build_consumer_candidate import acquire_reach
    inputs = folder / 'inputs'
    # Measured existing inventory plus conservative explicit build expansion.
    # The receipt keeps both; it is not an assertion that the factor is a proven
    # maximum. The runtime must still pass ordinary builder/storage failures.
    files = [p for p in inputs.rglob('*') if p.is_file() and not p.is_symlink()]
    size = sum(p.stat().st_size for p in files)
    storage(app['label'] + '-build', required_bytes=6 * size + 8 * 1024**3,
            required_inodes=6 * len(files) + 150000)
    reach = acquire_reach(wheel.path, 'linux-x86_64', WORK / 'reach-cache')
    assert facts(reach) == {'sha256': 'cf7f4e42f97e03d45a5edcd151144941a84bcbd3be0ae93ba4ea041623d2b6dc',
                            'size': 141894203}
    support = json.loads((ROOT / 'packaging/consumer/python-source.json').read_bytes())
    python_lock = json.loads((ROOT / 'packaging/consumer/python/lock.json').read_bytes())
    python_input = next(row for row in python_lock['assets'] if row['target'] == 'x86_64-unknown-linux-gnu')
    assert support['revision'] == '3935c23acc980b14a21231acd80726ef25a5a44c'
    assert (python_lock['python_version'], python_lock['release'], python_input['sha256'], python_input['size']) == (
        '3.13.18', '20261110', '50c774f6674740739f791c05a9177ed03e2fe02abebda9bca3512eb7309b37cc', 77155083)
    wheels = {path.name: facts(path) for path in (inputs / 'wheelhouse').glob('*.whl')}
    save(app['label'] + '-before-build.json', {
        'wheel': facts(wheel.path), 'reach': facts(reach), 'engineReceipt': facts(engines['receipt']),
        'wheels': wheels, 'python': python_input,
        'inputs': {name: facts(inputs / name) for name in
                   ('runtime-roots.txt', 'source-bindings.json', 'runtime-sources.json', 'materialization.json')},
        'runtimeRebuilt': True, 'published': False})
    manifest = build(app_wheel=wheel.path, wheelhouse=inputs / 'wheelhouse',
        runtime_requirements=inputs / 'runtime-roots.txt', source_bindings=inputs / 'source-bindings.json',
        runtime_sources=inputs / 'runtime-sources.json', source=app['revision'], target='linux-x86_64',
        cache=WORK / 'python-cache', output=folder / 'host', reach_archive=reach,
        sandbox_engine_prefix=engines['prefix'], sandbox_engine_receipt=engines['receipt'])
    from amplifier_web.consumer_bundles import validate_bundle
    validate_bundle(engines['reference'], expected_sha256=engines['sha256'])
    assert 'composition' not in manifest, 'Complete ZIP must be produced marker-free, never stripped'
    sealed = seal(folder / 'host', folder / 'archive', expected_sha256=digest(folder / 'host/bundle.json'),
                  target='linux-x86_64')
    save(app['label'] + '-sealed.json', {**sealed, 'published': False, 'runtimeRebuilt': True})
    return sealed


def export_portable(selected, transfer, candidates):
    """Portable input bytes only, never a staged home or installed venv."""
    folder = OUT / 'native-handoff'
    folder.mkdir()
    inventory = {}
    transferred = 0
    def copy(source, relative):
        nonlocal transferred
        target = folder / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        assert source.is_file() and not source.is_symlink()
        transferred += source.stat().st_size
        assert transferred < 15 * 1024**3 // 4, 'Portable export exceeds its 3.75 GiB byte budget'
        shutil.copyfile(source, target)
        inventory[relative] = facts(source)
        assert facts(target) == inventory[relative]
        return relative
    apps = {}
    for label in ('candidate', 'baseline'):
        app, built = transfer[label], candidates[label]
        wheel = ROOT / 'native-test-inputs' / label / app['wheel']['name']
        apps[label] = {'revision': app['revision'], 'version': app['version'], 'target': built['target'],
            'archive': copy(Path(built['archive']), label + '/complete.zip'),
            'manifest': copy(Path(built['manifest']), label + '/manifest.json'),
            'wheel': copy(wheel, label + '/' + wheel.name),
            'manifestSha256': built['manifestSha256'], 'archiveSha256': built['sha256']}
        producer = WORK / ('producer-' + label)
        for name in ('producer-inputs.json', 'frozen-sources.json', 'runtime-seed.lock',
                     'configuration.json', 'collection/collection.json', 'closure/pyproject.toml',
                     'closure/consumer-inputs.json', 'closure/uv.lock', 'inputs/uv.lock',
                     'inputs/materialization.json', 'inputs/wheel-receipts.json',
                     'inputs/source-bindings.json', 'inputs/runtime-sources.json'):
            copy(producer / name, 'evidence/' + label + '/' + name)
    inputs = WORK / 'producer-candidate/inputs'
    receipts = json.loads((inputs / 'wheel-receipts.json').read_bytes())
    wheels = {}
    for name, row in receipts.items():
        path = Path(row['path'])
        wheels[name] = {key: row[key] for key in ('sha256', 'revision', 'repository', 'subdirectory') if key in row}
        wheels[name]['path'] = copy(path, 'wheels/' + path.name)
    copy(OUT / 'published-engine-input.json', 'evidence/published-engine-input.json')
    copy(WORK / 'published-engine-reference/payload/runtime/sandbox-build.json',
         'evidence/original-sandbox-build.json')
    copy(ROOT / 'tests/fixtures/runtime_isolation_inputs.json', 'evidence/authored-original.json')
    # Observe the actual materialized NEW graph, not the earlier collector.
    closure = WORK / 'producer-candidate/closure'
    graph = capture_collector(closure, closure / '.venv/bin/python', 'materialized-graph')
    baseline_closure = WORK / 'producer-baseline/closure'
    baseline_graph = capture_collector(baseline_closure, baseline_closure / '.venv/bin/python',
                                       'baseline-materialized-graph')
    assert graph['resolved'] == baseline_graph['resolved'], 'Baseline/candidate materialized dependency graphs differ'
    copy(closure / 'resolution.json', 'evidence/candidate/materialized-graph.json')
    copy(baseline_closure / 'resolution.json', 'evidence/baseline/materialized-graph.json')
    for name in ('pyproject.toml', 'uv.lock', 'resolution.json', 'qualified-overrides.txt'):
        copy(WORK / 'host-resolution' / name, 'evidence/collector/' + name)
    for name in ('pyproject.toml', 'uv.lock', 'resolution.json', 'qualified-overrides.txt'):
        copy(WORK / 'producer-baseline/collector' / name, 'evidence/baseline-collector/' + name)
    # The original records retain original build paths as evidence. Only these
    # explicit relative artifact paths are execution inputs on the next host.
    value = {'schema': 1, 'candidate': selected['candidate'], 'applications': apps,
        'authored': selected, 'newGraph': graph['resolved'], 'wheels': wheels,
        'seedLock': 'evidence/candidate/closure/uv.lock', 'files': inventory,
        'harness': {name: digest(ROOT / name) for name in (
            'tests/fixtures/runtime_isolation_packaged.py', 'tests/fixtures/consumer_first_chat.py',
            'tests/fixtures/consumer_linux_network.py')},
        'published': False, 'containsQualifiedHome': False}
    (folder / 'handoff.json').write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')
    save('portable-handoff.json', {'manifest': facts(folder / 'handoff.json'), 'files': len(inventory),
                                 'native': 'unrun', 'containsQualifiedHome': False})
    return facts(folder / 'handoff.json')


def retention_budget():
    """Measure the complete /artifacts export against the owner's 4 GiB cap."""
    rows = [p for p in OUT.rglob('*')]
    assert all(not p.is_symlink() and (p.is_file() or p.is_dir()) for p in rows)
    files = [p for p in rows if p.is_file()]
    # Include per-member TAR/PAX overhead and a fixed final-receipt reserve.
    raw = sum(p.stat().st_size for p in files)
    bound = sum(((p.stat().st_size + 511) // 512) * 512 for p in files) + len(rows) * 4096 + 1024**2
    save('retention-budget.json', {'fileBytes': raw, 'members': len(rows),
                                 'tarUpperBudgetBytes': bound, 'limitBytes': 4 * 1024**3})
    assert bound < 4 * 1024**3, 'Retained export would exceed 4 GiB; native handoff must not proceed'


def main():
    assert sys.prefix == '/opt/unified-prepared/venv' and os.getuid() == 65534
    assert not any(os.environ.get(k) for k in ('GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'))
    assert not WORK.exists() and not (OUT / 'comparison.json').exists(), 'Inspect the original attempt; do not replay'
    WORK.mkdir(mode=0o700)
    temporary = WORK / 'tmp'; temporary.mkdir()
    os.environ.update(TMPDIR=str(temporary), PYTHONDONTWRITEBYTECODE='1')
    import tempfile
    tempfile.tempdir = str(temporary)
    sys.path[:0] = [str(ROOT / 'scripts'), str(ROOT)]
    contract = json.loads(Path(os.environ['AMPLIFIER_TEST_CONTRACT']).read_bytes())
    outcome = {'passed': False, 'results': {}, 'native': 'unrun', 'reused': [],
               'scope': 'DTU source/build phase only; native qualification follows after verified DTU retirement'}
    save('comparison.json', outcome)
    reuse = reusable_source_checks()
    # Ordinary known failures in one independent source group do not hide the
    # remaining results. Timeout/missing JUnit is a recorded failure, never skip.
    for name, selectors in SOURCE_GROUPS.items():
        if reuse and name != 'harness-source':
            count = {'changed-source': 323, 'preparation-source': 290,
                     'suspension-source': 169, 'health-source': 482}[name]
            outcome['results'][name] = {'cases': count, 'exit': 0, 'failure': 0, 'error': 0,
                                        'skipped': 0, 'reused': reuse}
            continue
        try:
            outcome['results'][name] = result(name, pytest_group(name, selectors))
        except Exception as error:
            outcome['results'][name] = {'errorType': type(error).__name__, 'passed': False}
        save('comparison.json', outcome)
    try:
        selected, transfer = authored_inputs(contract)
        try:
            outcome['baselineSource'] = ({'cases': 7, 'exit': 1, 'failure': 6, 'error': 0, 'skipped': 0,
                'expectedDifferenceVerified': True, 'reused': reuse} if reuse else baseline_source(transfer))
        except Exception as error:
            outcome['baselineSource'] = {'passed': False, 'errorType': type(error).__name__}
        save('comparison.json', outcome)
        build_cache_environment()
        project, python = resolve_collector(selected, transfer)
        candidates = {}
        engines = public_engines(selected)
        for label in ('candidate', 'baseline'):
            app = transfer[label]
            folder, wheel = collect_and_materialize(selected, app, project, python)
            candidates[label] = build_complete(selected, app, folder, wheel, engines)
        outcome['portableHandoff'] = export_portable(selected, transfer, candidates)
        outcome['buildPassed'] = True
        assert outcome['baselineSource'].get('expectedDifferenceVerified') is True
        for value in outcome['results'].values():
            passed(value)
        outcome['passed'] = True
    except BaseException as error:
        outcome['errorType'] = type(error).__name__
        raise
    finally:
        # Preserve the actual collector/closure locks and declarations, not just
        # a success boolean or a stale pre-existing hash.
        for folder in (WORK / 'host-resolution', WORK / 'producer-candidate', WORK / 'producer-baseline'):
            if folder.is_dir():
                target = OUT / folder.name
                target.mkdir(exist_ok=True)
                for name in ('pyproject.toml', 'uv.lock', 'resolution.json', 'qualified-overrides.txt',
                             'producer-inputs.json', 'frozen-sources.json', 'runtime-seed.lock',
                             'configuration.json', 'collection/collection.json',
                             'collector/pyproject.toml', 'collector/uv.lock', 'collector/resolution.json',
                             'closure/pyproject.toml', 'closure/consumer-inputs.json', 'closure/uv.lock', 'inputs/uv.lock',
                             'inputs/materialization.json', 'inputs/wheel-receipts.json',
                             'inputs/source-bindings.json', 'inputs/runtime-sources.json'):
                    path = folder / name
                    if path.is_file():
                        destination = target / name
                        destination.parent.mkdir(exist_ok=True, parents=True)
                        shutil.copyfile(path, destination)
        try:
            retention_budget()
        except BaseException as error:
            outcome.update(passed=False, buildPassed=False, retentionErrorType=type(error).__name__)
            raise
        finally:
            save('comparison.json', outcome)


if __name__ == '__main__':
    main()
