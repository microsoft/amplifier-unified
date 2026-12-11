"""Offline provider comparison inside the ordinary prepared Python guest only."""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

BASELINE = "28d6934b7924e20052b8011bdfc115505d8dc2a8"
FIXED = "8aa7e5abd87d075f45b47e9a87f1c5de123765eb"
STREAMING_FIXED = "0dcf2d172c09e549e8d3cae4e71801f3ff0cd3e4"
ROOT = Path('/workspace')
OUT = Path('/artifacts')
UV = '/opt/unified-prepared/bootstrap/bin/uv'
# Exact public resource selections in the diagnosed 0.142.19 runtime. Module
# dependencies remain those of the selected Unified lock, recorded separately.
WORK_SOURCES = {
    'work': ('amplifier-bundle-work', 'd4315cd73d1ba246fa847de0505137bce5d53368'),
    'foundation': ('amplifier-foundation', '471378ae5c49fe67e2d7422456e656e9acd5f954'),
    'skills': ('amplifier-bundle-skills', '5f05f98c60b5a1b3d17b7f6038014ab4df858c77'),
    'imagegen': ('amplifier-bundle-imagegen', '8acd3773102b77378c0d46da53a901f8297a38fc'),
    'context_intelligence': ('amplifier-bundle-context-intelligence', 'acf30139e1869f83854e619ad3625bf31b22df5b'),
    'routing': ('amplifier-bundle-routing-matrix', '2d25dd3ac991790f0ac912a0eb5e5c3e14bb0dcd'),
    'modes': ('amplifier-bundle-modes', 'a29ebceb72f02f4340290346d5a4fe0cf486dfec'),
}


def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def run(name, args, *, env=None, cwd=ROOT, check=True):
    with (OUT / (name + '.log')).open('x') as log:
        result = subprocess.run(args, cwd=cwd, env=env, stdout=log,
                                stderr=subprocess.STDOUT, timeout=600)
    print(name, result.returncode, flush=True)
    if check and result.returncode:
        raise RuntimeError(f'{name} failed; see retained log')
    return result.returncode


def cases(name):
    return list(ET.parse(OUT / (name + '.xml')).getroot().iter('testcase'))


def passed(name, code, expected=None):
    rows = cases(name)
    assert rows and (expected is None or len(rows) == expected), (name, len(rows), expected)
    assert code == 0 and not any(r.find(k) is not None for r in rows
                                for k in ('failure', 'error', 'skipped')), name
    return len(rows)


def main():
    assert sys.prefix == '/opt/unified-prepared/venv' and os.getuid() == 65534
    assert not any(os.environ.get(k) for k in ('GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'))
    assert not (OUT / 'comparison.json').exists(), 'Do not replay a completed comparison'
    temporary = ROOT / '.neon-tmp'
    temporary.mkdir()
    os.environ['TMPDIR'] = str(temporary)
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    info = os.statvfs(temporary)
    save('storage.json', {'workspaceFreeBytes': info.f_bavail * info.f_frsize,
                          'workspaceFreeInodes': info.f_favail})
    assert info.f_bavail * info.f_frsize > 3 * 1024**3
    save('runtime.json', {'python': sys.executable, 'version': sys.version,
        'contract': json.loads(Path(os.environ['AMPLIFIER_TEST_CONTRACT']).read_text()),
        'modules': {d.metadata['Name']: d.version for d in metadata.distributions()},
        'testSha256': hashlib.sha256((ROOT / 'tests/test_gemini_session_media.py').read_bytes()).hexdigest()})
    constraints = OUT / 'prepared-constraints.txt'
    constraints.write_text(''.join(f'{d.metadata["Name"]}=={d.version}\n' for d in metadata.distributions()))
    supplemental = ROOT / '.gemini-test-dependencies'
    run('supplemental-install', [UV, 'pip', 'install', '--target', str(supplemental),
        '--constraint', str(constraints), 'google-api-core==2.30.0',
        'googleapis-common-protos==1.76.0', 'proto-plus==1.29.0', 'protobuf==6.33.6'])
    # Export the maintained optional group at its lock, without editing/syncing
    # the immutable prepared environment. Avoid installing already present
    # packages into the overlay: their exact prepared origins must remain true.
    exported = OUT / 'work-requirements.txt'
    run('work-export', [UV, 'export', '--locked', '--only-group', 'work-media',
        '--no-emit-project', '--no-editable', '--no-hashes', '--output-file', str(exported)])
    installed = {d.metadata['Name'].lower().replace('_', '-') for d in metadata.distributions()}
    required = []
    for line in exported.read_text().splitlines():
        if not line or line.startswith('#'):
            continue
        name = line.split('==', 1)[0].split(' @ ', 1)[0].split('[', 1)[0].strip().lower().replace('_', '-')
        if name not in installed:
            required.append(line)
    remaining = OUT / 'work-missing-requirements.txt'
    remaining.write_text('\n'.join(required) + '\n')
    work_modules = ROOT / '.work-test-dependencies'
    run('work-module-install', [UV, 'pip', 'install', '--no-deps', '--target', str(work_modules),
        '--constraint', str(constraints), '--requirements', str(remaining)])
    sources = {}
    for name, (repo, revision) in WORK_SOURCES.items():
        checkout = ROOT / ('.work-source-' + name)
        run('source-clone-' + name, ['git', 'clone', '--no-checkout',
            'https://github.com/microsoft/' + repo, str(checkout)])
        run('source-checkout-' + name, ['git', '-C', str(checkout), 'checkout', '--detach', revision])
        assert subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip() == revision
        files = subprocess.check_output(['git', '-C', str(checkout), 'ls-files', '-z']).decode().split('\0')
        assert not subprocess.check_output(['git', '-C', str(checkout), 'diff', '--name-only', 'HEAD'])
        sources[name] = {'export': str(checkout), 'commit': revision,
            'files': {p: hashlib.sha256((checkout / p).read_bytes()).hexdigest()
                      for p in files if p and (checkout / p).is_file()}}
    save('work-sources.json', sources)
    source = ROOT / '.gemini-provider'
    baseline = ROOT / '.gemini-baseline'
    run('provider-clone', ['git', 'clone', '--no-checkout',
        'https://github.com/microsoft/amplifier-module-provider-gemini', str(source)])
    run('provider-fixed-checkout', ['git', '-C', str(source), 'checkout', '--detach', FIXED])
    run('provider-baseline-checkout', ['git', '-C', str(source), 'worktree', 'add', '--detach', str(baseline), BASELINE])
    loop_source = ROOT / '.streaming-source'
    run('loop-clone', ['git', 'clone', '--no-checkout',
        'https://github.com/microsoft/amplifier-module-loop-streaming', str(loop_source)])
    run('loop-fixed-checkout', ['git', '-C', str(loop_source), 'checkout', '--detach', STREAMING_FIXED])
    loop_targets = {}
    for label, checkout, revision in (('fixed', loop_source, STREAMING_FIXED),):
        assert subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip() == revision
        target = ROOT / ('.streaming-installed-' + label)
        run('loop-' + label + '-install', [UV, 'pip', 'install', '--no-deps', '--target', str(target), str(checkout)])
        loop_targets[label] = target
    # Parent's two CI fixture repairs do not change the already qualified loop.
    loop_changes = subprocess.check_output(['git', '-C', str(loop_source), 'diff',
        '--name-only', '237ee4fd587ec338049e74389d04adee09fe99c3', STREAMING_FIXED], text=True).splitlines()
    assert set(loop_changes) == {'tests/test_context_provider_identity.py',
                                 'tests/test_waiting_context_maintenance.py'}, loop_changes
    assert hashlib.sha256((loop_source / 'amplifier_module_loop_streaming/__init__.py').read_bytes()).hexdigest() == (
        '18342c3f3ee0979abfef9ad56508e48048f09457da63015b5c5ef00e4786574f')
    baseline_production = subprocess.check_output(['git', '-C', str(source), 'show',
        'a487bc71dd6da888cc46a51cc2d9994a86fabcf0:amplifier_module_provider_gemini/__init__.py'])
    assert baseline_production == (baseline / 'amplifier_module_provider_gemini/__init__.py').read_bytes()
    assert (source / 'tests/test_discovered_count_limits.py').read_bytes() == (
        baseline / 'tests/test_discovered_count_limits.py').read_bytes()
    outcome = {'baseline': BASELINE, 'fixed': FIXED, 'streaming': STREAMING_FIXED,
               'results': {}, 'passed': False}
    save('comparison.json', outcome)
    environments = {}
    for label, checkout, revision in (('baseline', baseline, BASELINE), ('fixed', source, FIXED)):
        assert subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip() == revision
        target = ROOT / ('.gemini-installed-' + label)
        run(label + '-install', [UV, 'pip', 'install', '--no-deps', '--target', str(target), str(checkout)])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (
                       target, loop_targets['fixed'], supplemental, work_modules, ROOT))),
                   AMPLIFIER_TEST_GEMINI_WIRE='1', AMPLIFIER_TEST_NEON_WORK='1',
                   UNIFIED_WORK_MEDIA_SOURCES=str(OUT / 'work-sources.json'),
                   UNIFIED_RUNTIME_PYTHON=sys.executable,
                   PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        environments[label] = env
        identity = '''import hashlib,importlib,importlib.metadata as m,json,sys
from pathlib import Path
out={}
for name in ('amplifier_module_provider_gemini','amplifier_foundation.session.media','amplifier_core','amplifier_module_context_managed','amplifier_module_loop_live','amplifier_module_loop_streaming','amplifier_web.surface_delivery'):
 p=Path(importlib.import_module(name).__file__).resolve();out[name]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
assert Path(out['amplifier_module_provider_gemini']['path']).is_relative_to(Path(sys.argv[1]))
assert Path(out['amplifier_module_provider_gemini']['path']).read_bytes()==(Path(sys.argv[2])/'amplifier_module_provider_gemini/__init__.py').read_bytes()
assert Path(out['amplifier_module_loop_streaming']['path']).is_relative_to(Path(sys.argv[3]))
assert Path(out['amplifier_module_loop_streaming']['path']).read_bytes()==(Path(sys.argv[4])/'amplifier_module_loop_streaming/__init__.py').read_bytes()
print(json.dumps({'imports':out,'packages':{d.metadata['Name']:{'version':d.version,'source':json.loads(d.read_text('direct_url.json') or 'null')} for d in m.distributions()}},sort_keys=True,indent=2))'''
        run(label + '-imports', [sys.executable, '-P', '-c', identity, str(target), str(checkout),
            str(loop_targets['fixed']), str(loop_source)], env=env)

    def pytest_run(name, targets, env, *, cwd=ROOT):
        evidence = OUT / (name + '-evidence')
        evidence.mkdir()
        # Import installed selected Streaming before exposing upstream test
        # helpers. Both repositories have a tests namespace; never mix processes.
        provider_target = ROOT / ('.gemini-installed-baseline' if env is environments['baseline']
                                  else '.gemini-installed-fixed')
        bootstrap = (
            "import sys,hashlib;from pathlib import Path;"
            "import amplifier_module_provider_gemini as g;"
            "q=Path(g.__file__).resolve();assert q.is_relative_to(Path(sys.argv.pop(1)));"
            "print('Gemini under test:',q,hashlib.sha256(q.read_bytes()).hexdigest(),flush=True);"
            "import amplifier_module_loop_streaming as s;"
            "p=Path(s.__file__).resolve();"
            "assert p.is_relative_to(Path(sys.argv.pop(1)));"
            "print('Streaming under test:',p,hashlib.sha256(p.read_bytes()).hexdigest(),flush=True);"
            "sys.path.insert(0,sys.argv.pop(1));"
            "import pytest;raise SystemExit(pytest.main(sys.argv[1:]))")
        return run(name, [sys.executable, '-P', '-c', bootstrap, str(provider_target), str(loop_targets['fixed']), str(cwd),
            '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider',
            '-o', 'asyncio_mode=' + ('auto' if cwd == ROOT else 'strict'),
            '-v', '--tb=short', '-ra',
            '--basetemp=' + str(temporary / name),
            '--junitxml=' + str(OUT / (name + '.xml')), *targets],
            env={**env, 'NEON_TEST_EVIDENCE': str(evidence)}, cwd=cwd, check=False)

    # Original independent groups passed at these unchanged inputs. The only
    # helper-test change is within the six setup_probe_ cases rerun below.
    reuse_paths = list((ROOT / 'amplifier_web').rglob('*.py')) + [
        ROOT / p for p in ('pyproject.toml', 'uv.lock',
            'tests/test_setup.py', 'tests/test_provider_probe_entrypoint.py',
            'tests/test_runtime_preparation.py', 'tests/test_consumer_worker_selection.py',
            'tests/test_prompt_suggestions.py', 'tests/test_discovery_probe_lifecycle.py',
            'tests/test_provider_probe.py')]
    inputs = {}
    for path in reuse_paths:
        body = path.read_bytes()
        if path.name == 'test_provider_probe.py':
            body = body[body.index(b"@pytest.mark.parametrize('source_field'"):]
        inputs[path.relative_to(ROOT).as_posix()] = hashlib.sha256(body).hexdigest()
    reuse_hash = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    assert len(inputs) == 641 and reuse_hash == (
        '4d86e77c481337e15760971c6a126fcfbf7a4af8e6366259deb1133eec4c4039'), 'Reassess passing evidence'
    outcome['reused'] = {'run': 48824617057,
        'artifactTarSha256': 'ab7dad3df402e43438007e4bb58dd7a39b60bcc3f3779f09739ef63daac61676',
        'inputSha256': reuse_hash, 'helperOtherCases': 337, 'helperSubtests': 222,
        'helperBaseline': '4 causal failures (three old import-policy mismatches, invalid selection reached spawn), 2 passes',
        'meaning': 'Retained original results, not newly run or retroactively green'}
    outcome['reusedHelperSlice'] = {
        'run': 48827436565,
        'artifactTarSha256': 'e4ba46ec727084f02bb9561e5f51053ecfe7c8e7213142072939a9658447afe4',
        'helperSetupCases': 6,
        'meaning': 'Helper query/admission uses its synthetic launch provider, not Gemini. '
                   'Exact helper source/tests/Core/Foundation inputs remain unchanged.',
    }
    assert hashlib.sha256((ROOT / 'tests/test_provider_probe.py').read_bytes()).hexdigest() == (
        'b1208aea491e00cb7466082097ca148eada5e8e3bc2fe099b1218135b2111392')
    save('comparison.json', outcome)
    # Provider changed; provider/media/strict Work must run afresh. The loop-only
    # and non-Gemini control slices retain their exact production/tests/deps.
    excluded = {'tests/test_neon_work_count.py', 'tests/test_gemini_session_media.py',
                'tests/fixtures/gemini_media_dtu_probe.py'}
    paths = [p for folder in ('amplifier_web', 'tests') for p in (ROOT / folder).rglob('*.py')
             if p.relative_to(ROOT).as_posix() not in excluded]
    paths += [ROOT / 'pyproject.toml', ROOT / 'uv.lock']
    retained = {p.relative_to(ROOT).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in paths}
    retained_hash = hashlib.sha256(json.dumps(retained, sort_keys=True).encode()).hexdigest()
    assert len(retained) == 2158 and retained_hash == (
        '524346c7886f13d18e85a312aba3f1d408a3f50bf9d56800f0f3bae47de86386'), 'Reassess prior loop evidence'
    outcome['reusedLoopSlices'] = {
        'run': 48839164195,
        'artifactTarSha256': 'ff9aebee5a13f0c63b4b2166294b39a202c1091ad2d884c03e1ed2f041b53f08',
        'inputSha256': retained_hash, 'loopCases': 220, 'riskCases': 222,
        'unifiedConsumerCases': 276,
        'baseline': {'cases': 80, 'failures': 52, 'passed': 28, 'error': 0, 'skipped': 0},
        'meaning': 'Original passing slices and causal reds retained, not newly executed',
    }
    save('comparison.json', outcome)
    code = pytest_run('baseline-provider',
        ['tests/test_discovered_count_limits.py', '-k', 'neon'],
        environments['baseline'], cwd=baseline)
    baseline_rows = cases('baseline-provider')
    outcome['results']['baseline-provider'] = {
        'exit': code, 'cases': len(baseline_rows),
        'failures': [row.get('name') for row in baseline_rows if row.find('failure') is not None],
        'meaning': 'Actual tests-first shared-window failure and passing controls on accepted77 production; not all controls must fail'}
    save('comparison.json', outcome)
    # Continue independent groups even when one reports a known assertion failure.
    groups = {
        'fixed-provider': (['-m', 'not live', '--import-mode=importlib',
                           'tests/test_discovered_count_limits.py', 'tests/test_native_count.py',
                           'tests/test_model_discovery.py', 'tests/test_model_listing.py',
                           'tests/test_list_models_retry.py', 'tests/test_published_context_window.py',
                           'tests/test_config_hygiene.py', 'tests/test_extra_request_params.py',
                           'tests/test_session_media.py', 'tests/test_tool_image_input.py',
                           'tests/test_thinking_level.py', 'tests/test_reasoning_effort.py',
                           'tests/test_streaming.py', 'tests/test_network_errors.py',
                           'tests/test_network_aiohttp_round3.py',
                           'tests/test_streaming_status_errors.py'], source),
        'fixed-work': (['tests/test_neon_work_count.py::test_neon_counts_full_strict_work_before_sdk_send',
                        'tests/test_neon_work_count.py::test_strict_work_keeps_unavailable_count_fail_closed'], ROOT),
        'fixed-media': (['tests/test_gemini_session_media.py'], ROOT),
        'fixed-loop-ci': (['tests/test_context_provider_identity.py',
                           'tests/test_waiting_context_maintenance.py'], loop_source),
    }
    for name, (targets, cwd) in groups.items():
        code = pytest_run(name, targets, environments['fixed'], cwd=cwd)
        outcome['results'][name] = {'exit': code, 'cases': len(cases(name))}
        save('comparison.json', outcome)
    assert len(baseline_rows) == 17
    assert outcome['results']['baseline-provider']['exit'] == 1
    assert outcome['results']['baseline-provider']['failures']
    assert not any(row.find(tag) is not None for row in baseline_rows for tag in ('error', 'skipped'))
    passed('fixed-work', outcome['results']['fixed-work']['exit'], expected=13)
    passed('fixed-media', outcome['results']['fixed-media']['exit'], expected=26)
    passed('fixed-loop-ci', outcome['results']['fixed-loop-ci']['exit'], expected=20)
    passed('fixed-provider', outcome['results']['fixed-provider']['exit'])
    new_cases = [row for row in cases('fixed-provider') if
                 row.get('classname', '').endswith('test_discovered_count_limits')
                 and 'neon' in row.get('name', '')]
    assert len(new_cases) == 17, len(new_cases)
    outcome['passed'] = True
    save('comparison.json', outcome)


if __name__ == '__main__':
    main()
