"""Offline provider comparison inside the ordinary prepared Python guest only."""
from __future__ import annotations

import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.request
import xml.etree.ElementTree as ET

BASELINE = "7e4ff59595d05f89bf7d909cf870c794b86bf344"
FIXED = "95301c40ec4d0145b9a5caa27dcde4ece384ddde"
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
    outcome = {'baseline': BASELINE, 'fixed': FIXED, 'results': {}, 'passed': False}
    save('comparison.json', outcome)
    environments = {}
    for label, checkout, revision in (('baseline', baseline, BASELINE), ('fixed', source, FIXED)):
        assert subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip() == revision
        target = ROOT / ('.gemini-installed-' + label)
        run(label + '-install', [UV, 'pip', 'install', '--no-deps', '--target', str(target), str(checkout)])
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (target, supplemental, work_modules, ROOT))),
                   AMPLIFIER_TEST_GEMINI_WIRE='1', AMPLIFIER_TEST_NEON_WORK='1',
                   UNIFIED_WORK_MEDIA_SOURCES=str(OUT / 'work-sources.json'),
                   PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        environments[label] = env
        identity = '''import hashlib,importlib,importlib.metadata as m,json,sys
from pathlib import Path
out={}
for name in ('amplifier_module_provider_gemini','amplifier_module_provider_gemini._capabilities','amplifier_foundation.session.media','amplifier_core','amplifier_module_context_managed','amplifier_module_loop_live','amplifier_module_loop_streaming','amplifier_web.surface_delivery'):
 p=Path(importlib.import_module(name).__file__).resolve();out[name]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
assert Path(out['amplifier_module_provider_gemini']['path']).is_relative_to(Path(sys.argv[1]))
assert Path(out['amplifier_module_provider_gemini']['path']).read_bytes()==(Path(sys.argv[2])/'amplifier_module_provider_gemini/__init__.py').read_bytes()
assert Path(out['amplifier_module_provider_gemini._capabilities']['path']).read_bytes()==(Path(sys.argv[2])/'amplifier_module_provider_gemini/_capabilities.py').read_bytes()
print(json.dumps({'imports':out,'packages':{d.metadata['Name']:{'version':d.version,'source':json.loads(d.read_text('direct_url.json') or 'null')} for d in m.distributions()}},sort_keys=True,indent=2))'''
        run(label + '-imports', [sys.executable, '-P', '-c', identity, str(target), str(checkout)], env=env)

    def pytest_run(name, targets, env, *, cwd=ROOT):
        return run(name, [sys.executable, '-P', '-m', 'pytest', '-p', 'pytest_asyncio.plugin',
            '-p', 'no:cacheprovider', '-o', 'asyncio_mode=auto', '-v', '--tb=short', '-ra',
            '--basetemp=' + str(temporary / name),
            '--junitxml=' + str(OUT / (name + '.xml')), *targets], env=env, cwd=cwd, check=False)

    # Model the old helper's actual source in its own process. Do not rewrite the
    # candidate checkout or pretend these transport/policy fixtures are native.
    helper_original = OUT / 'setup-baseline.py'
    with urllib.request.urlopen(
            'https://raw.githubusercontent.com/microsoft/amplifier-unified/'
            '88192f3b2eb8706afb991f02edce600b6ef3fe04/amplifier_web/setup.py',
            timeout=60) as response:
        original_bytes = response.read(200000)
    assert hashlib.sha256(original_bytes).hexdigest() == (
        'd6f6907098d17a5f7bc5131a6d88540ace6802f03d2aa9c6ebf7c2dfe2afd29a')
    helper_original.write_bytes(original_bytes)
    helper_code = """import sys,types
from pathlib import Path
sys.path.insert(0, '/workspace/tests')
import amplifier_web.setup as selected
old=types.ModuleType('amplifier_web._baseline_setup')
old.__package__='amplifier_web';old.__file__=selected.__file__
exec(compile(Path(sys.argv.pop(1)).read_bytes(),old.__file__,'exec'),old.__dict__)
selected.SetupManager=old.SetupManager
import pytest
raise SystemExit(pytest.main(sys.argv[1:]))
"""
    code = run('baseline-helper', [sys.executable, '-B', '-P', '-c', helper_code, str(helper_original),
        '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider', '-o', 'asyncio_mode=auto',
        '-v', '--tb=short', '-ra', '--basetemp=' + str(temporary / 'baseline-helper'),
        '--junitxml=' + str(OUT / 'baseline-helper.xml'),
        'tests/test_provider_probe.py', '-k', 'setup_probe_'], env=environments['fixed'], check=False)
    outcome['results']['baseline-helper'] = {'exit': code, 'cases': len(cases('baseline-helper')),
        'meaning': 'Expected modeled old helper failure, not actual Google inference'}
    save('comparison.json', outcome)
    code = pytest_run('baseline-strict',
        ['tests/test_neon_work_count.py::test_baseline_neon_refuses_strict_work_before_generation'],
        environments['baseline'])
    outcome['results']['baseline-strict'] = {'exit': code, 'cases': len(cases('baseline-strict')),
        'meaning': 'Expected actual strict-loop refusal and no generation; not successful baseline chat'}
    save('comparison.json', outcome)
    # Continue independent groups even when one reports a known assertion failure.
    groups = {
        'fixed-work': (['tests/test_neon_work_count.py::test_neon_counts_full_strict_work_before_sdk_send',
                        'tests/test_neon_work_count.py::test_strict_work_keeps_unavailable_count_fail_closed'], ROOT),
        'fixed-regression': (['tests/test_gemini_session_media.py'], ROOT),
        'fixed-work-fixture': (['tests/test_ordinary_work_tool_images.py',
                                'tests/test_tool_image_consumer_join.py'], ROOT),
        'fixed-helper': (['tests/test_provider_probe.py', 'tests/test_setup.py',
                         'tests/test_provider_probe_entrypoint.py', 'tests/test_runtime_preparation.py',
                         'tests/test_consumer_worker_selection.py', 'tests/test_prompt_suggestions.py',
                         'tests/test_discovery_probe_lifecycle.py'], ROOT),
        'fixed-provider': (['tests/test_native_count.py', 'tests/test_published_context_window.py',
                           'tests/test_session_media.py', 'tests/test_tool_image_input.py',
                           'tests/test_thinking_level.py', '-m', 'not live'], source),
    }
    for name, (targets, cwd) in groups.items():
        code = pytest_run(name, targets, environments['fixed'], cwd=cwd)
        outcome['results'][name] = {'exit': code, 'cases': len(cases(name))}
        save('comparison.json', outcome)
    passed('baseline-strict', outcome['results']['baseline-strict']['exit'], expected=2)
    helper_rows = cases('baseline-helper')
    assert outcome['results']['baseline-helper']['exit'] == 1 and len(helper_rows) == 6
    assert sum(row.find('failure') is not None for row in helper_rows) == 4
    assert not any(row.find(tag) is not None for row in helper_rows for tag in ('error', 'skipped'))
    passed('fixed-work', outcome['results']['fixed-work']['exit'], expected=13)
    passed('fixed-regression', outcome['results']['fixed-regression']['exit'], expected=26)
    passed('fixed-work-fixture', outcome['results']['fixed-work-fixture']['exit'])
    passed('fixed-helper', outcome['results']['fixed-helper']['exit'])
    passed('fixed-provider', outcome['results']['fixed-provider']['exit'])
    foundation = [r for r in cases('fixed-provider') if 'real_foundation_private_projection_protocol' in r.get('name', '')]
    assert len(foundation) == 12 and all(not list(r) for r in foundation)
    outcome['passed'] = True
    save('comparison.json', outcome)


if __name__ == '__main__':
    main()
