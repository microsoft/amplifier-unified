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

BASELINE = "8668bb821e9ae186e49aae74ed9db03d0836823b"
FIXED = "1035d09782961d0ec4769d79d981ea4c9a942b86"
ROOT = Path('/workspace')
OUT = Path('/artifacts')
UV = '/opt/unified-prepared/bootstrap/bin/uv'


def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def run(name, args, *, env=None, cwd=ROOT, check=True):
    with (OUT / (name + '.log')).open('w') as log:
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
        env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (target, supplemental, ROOT))),
                   AMPLIFIER_TEST_GEMINI_WIRE='1', PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
        environments[label] = env
        identity = '''import hashlib,importlib,importlib.metadata as m,json,sys
from pathlib import Path
out={}
for name in ('amplifier_module_provider_gemini','amplifier_foundation.session.media','amplifier_core','amplifier_module_context_managed','amplifier_module_loop_live','amplifier_web.surface_delivery'):
 p=Path(importlib.import_module(name).__file__).resolve();out[name]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
assert Path(out['amplifier_module_provider_gemini']['path']).is_relative_to(Path(sys.argv[1]))
assert Path(out['amplifier_module_provider_gemini']['path']).read_bytes()==(Path(sys.argv[2])/'amplifier_module_provider_gemini/__init__.py').read_bytes()
print(json.dumps({'imports':out,'packages':{d.metadata['Name']:d.version for d in m.distributions()}},sort_keys=True,indent=2))'''
        run(label + '-imports', [sys.executable, '-P', '-c', identity, str(target), str(checkout)], env=env)

    def pytest_run(name, targets, env, *, cwd=ROOT):
        return run(name, [sys.executable, '-P', '-m', 'pytest', '-p', 'pytest_asyncio.plugin',
            '-p', 'no:cacheprovider', '-o', 'asyncio_mode=auto', '-v', '--tb=short', '-ra',
            '--junitxml=' + str(OUT / (name + '.xml')), *targets], env=env, cwd=cwd, check=False)

    code = pytest_run('baseline-plain',
        ['tests/test_gemini_session_media.py::test_plain_text_skips_projection_without_media_refusal'],
        environments['baseline'])
    rows = cases('baseline-plain')
    outcome['results']['baseline-plain'] = {'exit': code, 'cases': len(rows)}
    save('comparison.json', outcome)
    assert code == 1 and len(rows) == 9
    assert all(r.find('failure') is not None and r.find('error') is None and r.find('skipped') is None
               and 'Gemini session media validation refused' in ''.join(r.find('failure').itertext()) for r in rows)
    # Continue independent groups even when one reports a known assertion failure.
    groups = {
        'fixed-regression': (['tests/test_gemini_session_media.py'], ROOT),
        'fixed-consumers': (['tests/test_narrow_tool_images.py', 'tests/test_media_model_scope.py',
                             'tests/test_native_media_registration.py'], ROOT),
        'fixed-provider': (['tests/test_session_media.py', 'tests/test_native_count.py',
                           'tests/test_thought_signatures.py', 'tests/test_tool_image_input.py', '-m', 'not live'], source),
    }
    for name, (targets, cwd) in groups.items():
        code = pytest_run(name, targets, environments['fixed'], cwd=cwd)
        outcome['results'][name] = {'exit': code, 'cases': len(cases(name))}
        save('comparison.json', outcome)
    passed('fixed-regression', outcome['results']['fixed-regression']['exit'], expected=35)
    passed('fixed-consumers', outcome['results']['fixed-consumers']['exit'])
    passed('fixed-provider', outcome['results']['fixed-provider']['exit'])
    foundation = [r for r in cases('fixed-provider') if 'real_foundation_private_projection_protocol' in r.get('name', '')]
    assert len(foundation) == 12 and all(not list(r) for r in foundation)
    outcome['passed'] = True
    save('comparison.json', outcome)


if __name__ == '__main__':
    main()
