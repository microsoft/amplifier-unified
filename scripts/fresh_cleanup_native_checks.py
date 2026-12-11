"""Ordinary native pytest suites on one disposable hosted runner, not release eligibility."""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tomllib
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SUITES = {'fresh-cleanup-native': ('test_environment_fresh_cleanup_native.py',
                                  ['test_native_unknown_cleanup_keeps_history_and_preserves_current_files']),
          'prepared-runtime-native': ('test_prepared_preset_native.py',
              ['test_native_default_prepared_preset_runtime[' + p + ']' for p in ('python-project', 'browser-test')]),
          'gemini-media-native': ('test_gemini_media_dtu_native.py',
                                  ['test_gemini_media_in_independent_prepared_guest']),
          'runtime-isolation-native': ('test_runtime_isolation_dtu_native.py',
                                       ['test_runtime_isolation_in_independent_prepared_guest'])}

SOURCE_SUITES = {'gemini-media-native', 'runtime-isolation-native'}


def run(args, *, cwd=ROOT, **kwargs):
    print('+', ' '.join(map(str, args)), flush=True)
    return subprocess.run(args, cwd=cwd, check=True, timeout=kwargs.pop('timeout', 600), **kwargs)


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, text=True, timeout=30).strip()


def record(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def constants(source):
    result = {}
    for node in ast.parse((source / 'amplifier_web/task_environments.py').read_text()).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if node.targets[0].id in {'DTU_COMMIT', 'APPROVED_IMAGE', 'REPOSITORY'}:
                result[node.targets[0].id] = ast.literal_eval(node.value)
    return result


def verify_cases(code, xml, suite):
    cases = ET.fromstring(xml).findall('.//testcase')
    assert code == 0 and [c.get('name') for c in cases] == SUITES[suite][1], 'Native cases missing, duplicated or failed'
    assert all(not any(c.find(tag) is not None for tag in ('failure', 'error', 'skipped')) for c in cases), 'Native cases did not pass'
    return len(cases)


def facts(path):
    with path.open('rb') as stream:
        return {'sha256': hashlib.file_digest(stream, 'sha256').hexdigest(), 'size': path.stat().st_size}


def reuse_application(source, output):
    """One terminal original, unchanged product, new harness; no rebuild or DTU."""
    contract = source / 'tests/fixtures/runtime_isolation_inputs.json'
    authored = json.loads(contract.read_bytes())
    reuse = authored['nativeReuse']
    assert reuse['run'] == 48864245270 and reuse['attempt'] == 1 and reuse['artifact'] == 16566370230
    revision = reuse['applicationRevision']
    assert revision == 'ba53b525d5c46beb004cf992d729313cff142dac'
    original_source = ROOT / '.ci/native-reuse-source'
    assert git(original_source, 'rev-parse', 'HEAD') == revision
    assert git(source, 'rev-parse', 'HEAD') == git(ROOT, 'rev-parse', 'HEAD'), 'Reuse requires one current harness revision'
    allowed = {'.github/workflows/python-checks.yml', 'scripts/fresh_cleanup_native_checks.py',
               'tests/test_runtime_isolation_dtu_native.py', 'tests/test_prepared_native_checks.py',
               'tests/fixtures/runtime_isolation_inputs.json', 'tests/fixtures/runtime_isolation_packaged.py'}
    def tree(folder):
        assert not git(folder, 'status', '--porcelain', '--untracked-files=no')
        return {row.split('\t', 1)[1]: row.split('\t', 1)[0]
                for row in git(folder, 'ls-tree', '-r', 'HEAD').splitlines()}
    old, current = tree(original_source), tree(source)
    tree(ROOT)
    changed = {name for name in old.keys() | current.keys() if old.get(name) != current.get(name)}
    assert changed <= allowed, 'Product/source inputs changed: ' + repr(sorted(changed - allowed))
    original_authored = json.loads((original_source / contract.relative_to(source)).read_bytes())
    assert {k: v for k, v in authored.items() if k != 'nativeReuse'} == original_authored
    original = Path(os.environ['RUNNER_TEMP']).resolve() / 'runtime-isolation-original'
    # download-artifact extracts the outer ZIP. Verify the consumed members,
    # including the owner's TAR digest; do not claim a newly computed ZIP hash.
    for name, expected in reuse['files'].items():
        path = original / name
        assert not Path(name).is_absolute() and '..' not in Path(name).parts
        assert path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(original)
        assert facts(path) == expected, 'Original artifact member differs: ' + name
        if path.suffix in {'.json', '.txt'}:
            target = output / 'original' / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    prior = json.loads((original / 'selection.json').read_bytes())
    assert prior['candidate'] == prior['revision'] == revision and prior['runId'] == str(reuse['run'])
    assert prior['candidateTree'] == git(original_source, 'rev-parse', 'HEAD^{tree}')
    assert prior['runAttempt'] == str(reuse['attempt']) and prior['suite'] == 'runtime-isolation-native'
    old_source = json.loads((original / 'source.json').read_bytes())
    assert all(old_source[k] == v for k, v in prior.items())
    assert all(old_source[k] == v for k, v in constants(source).items())
    failed = json.loads((original / 'hosted-native-result.json').read_bytes())
    assert failed['passed'] is False and failed['controllerExit'] == 1
    assert failed['inputManifestSha256'] == reuse['handoffSha256']
    wheel_name, = [name for name in reuse['files'] if name.endswith('.whl')]
    wheel = original / wheel_name
    declaration = tomllib.loads((source / 'pyproject.toml').read_text())
    target = declaration['tool']['hatch']['build']['targets']['wheel']
    mappings = target['force-include']
    members = {}
    with zipfile.ZipFile(wheel) as package:
        stamp = json.loads(package.read('amplifier_web/release-source.json'))
        assert stamp == {'schema': 1, 'repository': 'microsoft/amplifier-unified',
                         'revision': revision, 'version': declaration['project']['version']}
        for name in package.namelist():
            if name.endswith('/') or '.dist-info/' in name or name == 'amplifier_web/release-source.json':
                continue
            origins = [source / old / name[len(new):].lstrip('/') if name != new else source / old
                       for old, new in mappings.items() if name == new or name.startswith(new + '/')]
            if not origins:
                origins = [source / p / name[len(Path(p).name):].lstrip('/')
                           for p in target['packages'] if name.startswith(Path(p).name + '/')]
            origin, = origins
            assert origin.is_file() and origin.read_bytes() == package.read(name), 'App wheel/source differs: ' + name
            members[name] = hashlib.sha256(package.read(name)).hexdigest()
    installed = json.loads((original / 'installed-origins.json').read_bytes())
    assert installed['wheelSha256'] == reuse['files'][wheel_name]['sha256']
    assert all(members['amplifier_web/' + name + '.py'] == row['sha256']
               for name, row in installed['members'].items())
    witness = {'schema': 1, 'kind': 'native-only-portable-reuse', 'original': reuse,
        'applicationRevision': revision, 'harnessRevision': git(source, 'rev-parse', 'HEAD'),
        'harness': {name: facts(source / name)['sha256'] for name in (
            'tests/fixtures/runtime_isolation_packaged.py', 'tests/fixtures/consumer_first_chat.py',
            'tests/fixtures/consumer_linux_network.py')},
        'sourceProof': {'changed': sorted(changed), 'unchangedTrackedFiles': len(old.keys() - changed),
                        'wheelPayloadMembers': len(members), 'version': stamp['version']},
        'newDtuCreated': False, 'originalNativePassed': False, 'native': 'unrun',
        'transferVerification': 'extracted member hashes and original owner TAR digest; not a new outer ZIP digest'}
    record(output / 'reuse-delivery.json', witness)
    return wheel, original / 'requirements.txt'


def main():
    suite = os.environ['CHECK_SUITE']
    filename, _ = SUITES[suite]
    output = ROOT / 'output' / suite
    output.mkdir(parents=True, exist_ok=True)
    source = Path(os.environ.get('NATIVE_CANDIDATE_ROOT', str(ROOT))).resolve()
    if suite == 'runtime-isolation-native':
        # Keep the exact source checkout separate from generated logs. Original
        # application reuse and a newly built application's stamp stay distinct.
        assert os.environ.get('CANDIDATE_REF') and source != ROOT
    root = Path(os.environ['CLEANUP_NATIVE_ROOT']).resolve()
    assert root.parent == Path(os.environ['RUNNER_TEMP']).resolve() and not root.exists()
    root.mkdir(mode=0o700)
    assert sys.platform == 'linux' and os.environ['GITHUB_ACTIONS'] == 'true'
    assert git(ROOT, 'rev-parse', 'HEAD') == os.environ['GITHUB_SHA']
    selected = {'suite': suite, 'fullSuite': False, 'targets': ['tests/' + filename],
                'revision': git(ROOT, 'rev-parse', 'HEAD'), 'tree': git(ROOT, 'rev-parse', 'HEAD^{tree}'),
                'candidate': git(source, 'rev-parse', 'HEAD'), 'candidateTree': git(source, 'rev-parse', 'HEAD^{tree}'),
                'runId': os.environ['GITHUB_RUN_ID'], 'runAttempt': os.environ['GITHUB_RUN_ATTEMPT'],
                'workflowSha': os.environ.get('GITHUB_WORKFLOW_SHA'), 'native': 'unrun'}
    rebuild = suite == 'runtime-isolation-native' and 'nativeRebuild' in json.loads(
        (source / 'tests/fixtures/runtime_isolation_inputs.json').read_bytes())
    if suite == 'runtime-isolation-native':
        selected.update(testedApplicationRevision=selected['candidate'] if rebuild else
                        'ba53b525d5c46beb004cf992d729313cff142dac',
                        originalRun=48864245270, newDtuCreated=False)
    record(output / 'selection.json', selected)
    assert not os.environ.get('CANDIDATE_REF') or selected['candidate'] == os.environ['CANDIDATE_REF']
    fixed = constants(source)
    record(output / 'source.json', {**selected, **fixed, 'trust': 'reviewed first-party checkout test; NOT official release qualification'})
    reuse = suite == 'runtime-isolation-native'
    core = ROOT / '.ci/dtu-core'
    if reuse:
        assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
        if rebuild:
            assert selected['candidate'] == selected['revision'], 'Use one exact producer/harness revision'
            sys.path.insert(0, str(source / 'tests/fixtures'))
            from runtime_isolation_rebuild import prepare
            wheel, requirements = prepare(source, ROOT / '.ci/native-reuse-source', output)
        else:
            wheel, requirements = reuse_application(source, output)
        # Qualify the new hosted namespace; the original DTU's independent
        # absence/admission/dependency receipts are checked before native work.
        run([sys.executable, '-B', '-I', str(source / 'tests/fixtures/runtime_isolation_packaged.py'),
             '--namespace-preflight', '--output', str(root / 'native-namespace-preflight.json')], timeout=45)
    else:
        assert git(core, 'rev-parse', 'HEAD') == fixed['DTU_COMMIT']
        run(['docker', 'version']); run(['docker', 'compose', 'version'])
    if suite in SOURCE_SUITES and not reuse:
        daemon = subprocess.check_output(
            ['docker', '--host', 'unix:///var/run/docker.sock', 'info', '--format', '{{.ID}}'],
            text=True, timeout=30).strip()
        assert daemon and daemon != 'ea270c64-da9b-4e45-b998-c097d9914fca', 'Do not use the unresolved local daemon'
        record(output / 'independent-daemon.json', {'engineId': daemon,
            'runnerName': os.environ.get('RUNNER_NAME'), 'runnerEnvironment': os.environ.get('RUNNER_ENVIRONMENT')})
        assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
        run([sys.executable, 'scripts/web_client_build.py', 'prepare'], cwd=source)
    if not reuse:
        # Other suites retain their ordinary selected-app preparation.
        run(['uv', 'sync', '--locked', '--no-dev', '--no-editable'], cwd=source, timeout=900)
        dist = output / 'dist'
        run(['uv', 'build', '--wheel', '--out-dir', str(dist)], cwd=source)
        wheel, = dist.glob('*.whl')
        packages = subprocess.check_output(['uv', 'pip', 'freeze', '--python', str(source / '.venv/bin/python')], text=True)
        requirements = output / 'requirements.txt'
        requirements.write_text('\n'.join(p for p in packages.splitlines() if not p.startswith(('#', '-e ', 'amplifier-unified'))) + '\n')
    prefix = root / 'installed'
    run(['uv', 'venv', '--python', '3.13', str(prefix)])
    python = prefix / 'bin/python'
    if not rebuild:
        run(['uv', 'pip', 'install', '--python', str(python), '--no-deps', '-r', str(requirements)], timeout=900)
        run(['uv', 'pip', 'install', '--python', str(python), '--no-deps', str(wheel)])
    packages = tomllib.loads((ROOT / 'uv.lock').read_text())['package']
    # Rebuild source tests use the original complete 128-wheel graph plus these
    # locked pytest tools, not a no-dev environment missing Foundation.
    tool_names = (('pytest', 'pytest-asyncio', 'pytest-aiohttp', 'iniconfig', 'pluggy', 'pygments', 'packaging')
                  if rebuild else ('pytest', 'pytest-asyncio'))
    tools = [name + '==' + next(p['version'] for p in packages if p['name'] == name) for name in tool_names]
    run(['uv', 'pip', 'install', '--python', str(python), '--only-binary', ':all:', *tools])
    run(['uv', 'pip', 'check', '--python', str(python)])
    if rebuild:
        # The helper retains ordinary failures, real baseline assertion frames
        # and current source checks separately from the original build evidence.
        try:
            with (output / 'rebuild.log').open('x') as stream:
                run([str(python), '-B', '-I', str(source / 'tests/fixtures/runtime_isolation_rebuild.py'),
                     '--source', str(source), '--root', str(root), '--output', str(output)],
                    cwd=root, stdout=stream, stderr=subprocess.STDOUT, timeout=3000)
        except subprocess.TimeoutExpired:
            record(output / 'rebuild-custody.json', {'state': 'UNKNOWN', 'descendantsSettled': False,
                   'reason': 'Producer timed out; retain this exact allocation/results and inspect before replay'})
            raise
        rebuilt = json.loads((output / 'rebuild-result.json').read_bytes())
        assert rebuilt['native'] == 'unrun' and rebuilt['published'] is False
        wheel = Path(rebuilt['wheel'])
    identity = hashlib.sha256(fixed['DTU_COMMIT'].encode()).hexdigest()[:24]
    core_environment = root / 'app/smart-tools/installs' / identity / 'venv'
    if not reuse:
        run(['uv', 'sync', '--locked', '--no-dev', '--no-default-groups', '--project', str(core)],
            env={**os.environ, 'UV_PROJECT_ENVIRONMENT': str(core_environment)}, timeout=900)
        run(['docker', 'pull', fixed['APPROVED_IMAGE']], timeout=300)
    # One ordinary installed boundary: selected members, wheel and actual imports.
    code = '''import base64,csv,io,importlib,importlib.metadata as m,hashlib,json,sys,zipfile
from pathlib import Path
wheel,source=map(Path,sys.argv[1:3]);d=m.distribution('amplifier-unified');out={}
names=('task_environments','test_environment_worker','environment_cleanup_execution','environment_cleanup_launcher','environment_retention')
if sys.argv[3]=='True': names=('runtime',*names)
assert json.loads(d.read_text('direct_url.json'))['url']==wheel.as_uri()
with zipfile.ZipFile(wheel) as z:
 records=dict((r[0],r[1:]) for r in csv.reader(io.StringIO(z.read(next(n for n in z.namelist() if n.endswith('.dist-info/RECORD'))).decode())))
 for n in names:
  p=Path(importlib.import_module('amplifier_web.'+n).__file__).resolve();member='amplifier_web/'+n+'.py'
  assert p.is_relative_to(Path(sys.prefix)) and p.read_bytes()==z.read(member)==(source/member).read_bytes()
  assert records[member]==['sha256='+base64.urlsafe_b64encode(hashlib.sha256(p.read_bytes()).digest()).decode().rstrip('='),str(len(p.read_bytes()))]
  out[n]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
print(json.dumps({'prefix':sys.prefix,'wheelSha256':hashlib.sha256(wheel.read_bytes()).hexdigest(),'members':out},indent=2))'''
    with (output / 'installed-origins.json').open('w') as stream:
        run([str(python), '-I', '-c', code, str(wheel), str(source), str(rebuild)], cwd=root, stdout=stream)
    harness = root / 'harness'; harness.mkdir()
    helpers = ('test_prepared_preset_native.py',) if suite in SOURCE_SUITES and not reuse else ()
    for name in (filename, 'native_cleanup_fixture.py', *helpers):
        shutil.copyfile(ROOT / 'tests' / name, harness / name)
    env = {k: v for k, v in os.environ.items() if k not in ('PYTHONPATH', 'VIRTUAL_ENV', 'GH_TOKEN', 'GITHUB_TOKEN')}
    env.update(CLEANUP_NATIVE_ROOT=str(root), CLEANUP_NATIVE_OUTPUT=str(output),
               NATIVE_SOURCE_ROOT=str(source),
               PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    if not reuse:
        env['UNIFIED_DTU_PYTHON'] = str(core_environment / 'bin/python')
    bootstrap = 'import sys;sys.path.insert(0,sys.argv.pop(1));import pytest;raise SystemExit(pytest.main(sys.argv[1:]))'
    if reuse and not rebuild:
        # Current harness cases on these prepared hosted dependencies only. No
        # repeated 1,297-case source stamp or another build/guest campaign.
        with (output / 'harness-source.log').open('x') as stream:
            run([str(python), '-I', '-c', bootstrap, str(ROOT / 'tests'), '-p', 'pytest_asyncio.plugin',
                 '-c', '/dev/null', '--rootdir=' + str(ROOT), '-p', 'no:cacheprovider',
                 '-o', 'asyncio_mode=auto', '-v', '--tb=short', str(ROOT / 'tests/test_prepared_native_checks.py'),
                 '--junitxml=' + str(output / 'harness-source.xml')], cwd=root, env=env,
                stdout=stream, stderr=subprocess.STDOUT)
        cases = ET.parse(output / 'harness-source.xml').findall('.//testcase')
        assert cases and all(not any(c.find(t) is not None for t in ('failure', 'error', 'skipped')) for c in cases)
    with (output / 'pytest.log').open('w') as stream:
        result = subprocess.run([str(python), '-I', '-c', bootstrap, str(harness), '-p', 'pytest_asyncio.plugin',
            '-c', '/dev/null', '--rootdir=' + str(harness), '-p', 'no:cacheprovider',
            '-o', 'asyncio_mode=auto', '-v', '-s', '--tb=short', filename,
            '--junitxml=' + str(output / 'junit.xml')], cwd=harness, env=env, stdout=stream, stderr=subprocess.STDOUT,
            timeout=4200 if suite == 'runtime-isolation-native' else 2100)
    count = verify_cases(result.returncode, (output / 'junit.xml').read_bytes(), suite)
    record(output / 'result.json', {**selected, 'native': 'passed', 'passed': True, 'cases': count,
        'returncode': result.returncode, **({'scope': 'qualification' if rebuild else 'startup-diagnostic',
                                           'fullQualification': rebuild}
                                         if reuse else {})})


if __name__ == '__main__':
    main()
