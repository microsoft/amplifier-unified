"""Current-union offline qualification in the ordinary prepared Python guest.

The maintained gemini-media-native outer owns guest stop/removal, independent
absence and dependency retirement. No baseline replay, packaging or live Google.
"""
from __future__ import annotations

import ast
import hashlib
import importlib.metadata as metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

FIXED = "fc8a99e0e78d0000dd8855397b897074259950f2"
STREAMING_FIXED = "0dcf2d172c09e549e8d3cae4e71801f3ff0cd3e4"
GEMINI_SHA256 = "82e2c0dc98feffacd6a2f74a9d66e0363bd754bd1182f4d9c375e84068fb3105"
STREAMING_SHA256 = "18342c3f3ee0979abfef9ad56508e48048f09457da63015b5c5ef00e4786574f"
ROOT = Path('/workspace')
OUT = Path('/artifacts')
UV = '/opt/unified-prepared/bootstrap/bin/uv'
# Resource inputs from the qualified full Work fixture, not installed-module
# identities. The selected Unified lock and each process's imports are separate.
WORK_SOURCES = {
    'work': ('amplifier-bundle-work', 'd4315cd73d1ba246fa847de0505137bce5d53368'),
    'foundation': ('amplifier-foundation', '471378ae5c49fe67e2d7422456e656e9acd5f954'),
    'skills': ('amplifier-bundle-skills', '5f05f98c60b5a1b3d17b7f6038014ab4df858c77'),
    'imagegen': ('amplifier-bundle-imagegen', '8acd3773102b77378c0d46da53a901f8297a38fc'),
    'context_intelligence': ('amplifier-bundle-context-intelligence', 'acf30139e1869f83854e619ad3625bf31b22df5b'),
    'routing': ('amplifier-bundle-routing-matrix', '2d25dd3ac991790f0ac912a0eb5e5c3e14bb0dcd'),
    'modes': ('amplifier-bundle-modes', 'a29ebceb72f02f4340290346d5a4fe0cf486dfec'),
}
PROVIDER_TESTS = [
    'tests/test_session_media.py', 'tests/test_tool_image_input.py',
    'tests/test_native_count.py', 'tests/test_discovered_count_limits.py',
]
GROUPS = {
    'shared-work-sdk': ['tests/test_openai_work_tool_images.py'],
}
REUSE_EXCLUDED = {
    'tests/fixtures/gemini_media_dtu_probe.py', 'tests/test_gemini_session_media.py',
    'tests/test_openai_work_tool_images.py', 'tests/test_consumer_candidate_build.py',
}
# Preimport the installed overlays before exposing the upstream tests namespace.
# Record identity in EVERY test process, not just a preparer's selection receipt.
BOOTSTRAP = '''import hashlib,importlib,importlib.metadata as m,json,sys
from pathlib import Path
provider_target,provider_source,loop_target,loop_source,output,cwd = [Path(sys.argv.pop(1)) for _ in range(6)]
expected = json.loads(sys.argv.pop(1))
imports={}
for name in ('amplifier_module_provider_gemini','google.genai','amplifier_foundation.session.media','amplifier_core','amplifier_module_context_managed','amplifier_module_context_simple','amplifier_module_loop_live','amplifier_module_loop_streaming','amplifier_web.surface_delivery'):
 p=Path(importlib.import_module(name).__file__).resolve()
 imports[name]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
packages=[{'name':d.metadata['Name'],'version':d.version,'location':str(d.locate_file('')),'source':json.loads(d.read_text('direct_url.json') or 'null')} for d in m.distributions()]
(output/'imports.json').write_text(json.dumps({'imports':imports,'packages':packages},indent=2,sort_keys=True)+'\\n')
for name,target,source in (('amplifier_module_provider_gemini',provider_target,provider_source),('amplifier_module_loop_streaming',loop_target,loop_source)):
 p=Path(imports[name]['path'])
 assert p.is_relative_to(target), (name,p,target)
 assert imports[name]['sha256']==expected[name], (name,imports[name])
 assert p.read_bytes()==(source/name/'__init__.py').read_bytes()
print('Actual imports:',json.dumps(imports,sort_keys=True),flush=True)
sys.path.insert(0,str(cwd))
import pytest
if cwd != Path('/workspace'):
 import socket
 def no_network(*args,**kwargs):
  pytest.fail('Offline provider qualification cannot open a socket or resolve DNS')
 socket.socket.connect = socket.socket.connect_ex = no_network
 socket.create_connection = socket.getaddrinfo = no_network
class Collection:
 def pytest_collection_finish(self,session):
  (output/'collection.json').write_text(json.dumps([item.nodeid for item in session.items],indent=2)+'\\n')
raise SystemExit(pytest.main(sys.argv[1:],plugins=[Collection()]))
'''


def save(name, value):
    (OUT / name).write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run(name, args, *, env=None, cwd=ROOT, check=True):
    with (OUT / (name + '.log')).open('x') as log:
        result = subprocess.run(args, cwd=cwd, env=env, stdout=log,
                                stderr=subprocess.STDOUT, timeout=600)
    print(name, result.returncode, flush=True)
    if check and result.returncode:
        raise RuntimeError(f'{name} failed; see retained log')
    return result.returncode


def checkout(name, repo, revision):
    source = ROOT / ('.source-' + name)
    run(name + '-clone', ['git', 'clone', '--no-checkout',
        'https://github.com/microsoft/' + repo, str(source)])
    run(name + '-fetch', ['git', '-C', str(source), 'fetch', 'origin', revision])
    run(name + '-checkout', ['git', '-C', str(source), 'checkout', '--detach', revision])
    assert subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip() == revision
    return source


def result(name, code):
    """Missing XML/collection, skips and errors stay failures; other groups run."""
    row = {'exit': code, 'passed': False}
    try:
        collected = json.loads((OUT / (name + '-evidence') / 'collection.json').read_text())
        cases = list(ET.parse(OUT / (name + '.xml')).getroot().iter('testcase'))
        row.update(collected=len(collected), cases=len(cases),
            failures=sum(r.find('failure') is not None for r in cases),
            errors=sum(r.find('error') is not None for r in cases),
            skipped=sum(r.find('skipped') is not None for r in cases))
        row['passed'] = (code == 0 and bool(collected) and len(cases) == len(collected)
                         and not any(row[k] for k in ('failures', 'errors', 'skipped')))
        if name == 'fixed-provider':
            foundation = [r for r in cases if 'real_foundation_private_projection_protocol' in r.get('name', '')]
            row['realFoundationMediaCases'] = len(foundation)
            row['passed'] &= len(foundation) == 12 and all(
                r.find(k) is None for r in foundation for k in ('failure', 'error', 'skipped'))
    except (OSError, ValueError, ET.ParseError) as error:
        row['reportError'] = str(error)
    return row


def main():
    assert sys.prefix == '/opt/unified-prepared/venv' and os.getuid() == 65534
    assert not any(os.environ.get(k) for k in (
        'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
        'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'))
    assert not (OUT / 'comparison.json').exists(), 'Inspect the original attempt; do not replay it'
    outcome = {'fixed': FIXED, 'streaming': STREAMING_FIXED, 'results': {}, 'passed': False,
               'scope': 'Current-union isolated source qualification; no installed-host or live Google claim',
               'priorEvidence': 'Parent retains finite cache/native/loop results separately; none relabelled as this run'}
    save('comparison.json', outcome)
    # /tmp is a small tmpfs in this guest. Every temp/cache/home is on workspace
    # disk; the prepared venv stays immutable and receives no sync/install.
    for variable, directory in (
        ('TMPDIR', 'tmp'), ('TEMP', 'tmp'), ('TMP', 'tmp'), ('HOME', 'home'),
        ('XDG_CACHE_HOME', 'cache'), ('UV_CACHE_DIR', 'uv-cache'), ('PIP_CACHE_DIR', 'pip-cache')):
        path = ROOT / '.gemini-qualification' / directory
        path.mkdir(parents=True, exist_ok=True)
        os.environ[variable] = str(path)
    temporary = Path(os.environ['TMPDIR'])
    sys.dont_write_bytecode = True
    os.environ['PYTHONDONTWRITEBYTECODE'] = '1'
    info = os.statvfs(temporary)
    save('storage.json', {'workspaceFreeBytes': info.f_bavail * info.f_frsize,
                          'workspaceFreeInodes': info.f_favail})
    assert info.f_bavail * info.f_frsize > 3 * 1024**3
    inputs = {target.split('::')[0] for targets in GROUPS.values() for target in targets}
    inputs.update(('pyproject.toml', 'uv.lock', 'tests/conftest.py',
        'tests/fixtures/gemini_media_dtu_probe.py', 'tests/fixtures/ordinary_work_image_fixture.py',
        'scripts/collect_consumer_inputs.py', 'scripts/consumer_desktop_inputs.py',
        'scripts/platform_release.py', 'scripts/release.py'))
    save('runtime.json', {'python': sys.executable, 'version': sys.version,
        'contract': json.loads(Path(os.environ['AMPLIFIER_TEST_CONTRACT']).read_text()),
        'modules': {d.metadata['Name']: d.version for d in metadata.distributions()},
        'inputSha256': {p: sha(ROOT / p) for p in sorted(inputs)}})
    # The first current-union run executed these passing groups. Only the three
    # failing test files change; retain the original result rather than restamp it.
    paths = [p for folder in ('amplifier_web', 'tests', 'scripts', 'components')
             for p in (ROOT / folder).rglob('*.py')
             if p.relative_to(ROOT).as_posix() not in REUSE_EXCLUDED]
    paths += list((ROOT / 'components').rglob('*.json'))
    paths += [ROOT / 'pyproject.toml', ROOT / 'uv.lock']
    reused = {p.relative_to(ROOT).as_posix(): sha(p) for p in paths}
    reused_digest = hashlib.sha256(json.dumps(reused, sort_keys=True).encode()).hexdigest()
    save('reuse-inputs.json', {'count': len(reused), 'sha256': reused_digest, 'files': reused})
    assert len(reused) == 2336 and reused_digest == (
        '7ee0313306db325f87d7138e9b59ef591b187781a0ae104326ce4dd1e02b4dd9')
    helpers = {node.name: ast.dump(node, include_attributes=False)
               for node in ast.parse((ROOT / 'tests/test_openai_work_tool_images.py').read_text()).body
               if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
               and not node.name.startswith('test_')}
    helper_digest = hashlib.sha256(json.dumps(helpers, sort_keys=True).encode()).hexdigest()
    assert helper_digest == '7c4228bd7956623473e5b8ea6cc8316f6f8e053e28f08d6fbde4a5d2c5aa2f02'
    outcome['reused'] = {
        'run': 48888611067, 'attempt': 1, 'originalConclusion': 'failure',
        'artifactSha256': '98a95e9d5994e0f6e623495743a21c5698f2bb6fae8efead17511eb3adadf8cf',
        'inputsSha256': reused_digest, 'inputs': len(reused),
        'sharedSdkHelpersAstSha256': helper_digest,
        'passedCases': {'provider': 406, 'strictWork': 13, 'sharedFixtures': 34,
                        'legacyComposer': 23, 'inputCollection': 55,
                        'producerPublication': 281},
        'meaning': '812 original passes, not rerun; original 14 failures retained. '
                   'Changed test files run in full. Imported helper definitions must remain unchanged.',
    }
    repaired_inputs = {
        'tests/test_gemini_session_media.py': '562eb05b951a9df257d69d309b417db73f5f8349b143e21e38417838057e09f3',
        'tests/test_consumer_candidate_build.py': '2c60841991f61a199664c81ada37fb6cb4edbcacd34709b2c59d0a9c29463394',
    }
    assert all(sha(ROOT / path) == digest for path, digest in repaired_inputs.items())
    outcome['reusedRepairs'] = {
        'run': 48893073014, 'attempt': 1, 'originalConclusion': 'failure',
        'artifactSha256': '7de8e82c7f35471552960add2beeca1bb6bdf9dfb7ba835a4a83102f86a15785',
        'inputs': repaired_inputs, 'passedCases': {'media': 35, 'producerCandidate': 102},
        'meaning': '137 passing cases reused at unchanged inputs. Three OpenAI cases '
                   'remain failed in that original run; their whole file runs now.',
    }
    save('comparison.json', outcome)
    constraints = OUT / 'prepared-constraints.txt'
    constraints.write_text(''.join(f'{d.metadata["Name"]}=={d.version}\n' for d in metadata.distributions()))
    supplemental = ROOT / '.gemini-test-dependencies'
    run('supplemental-install', [UV, 'pip', 'install', '--target', str(supplemental),
        '--constraint', str(constraints), 'google-api-core==2.30.0',
        'googleapis-common-protos==1.76.0', 'proto-plus==1.29.0', 'protobuf==6.33.6'])
    # Export only the maintained optional group, install only missing packages.
    exported = OUT / 'work-requirements.txt'
    run('work-export', [UV, 'export', '--locked', '--only-group', 'work-media',
        '--no-emit-project', '--no-editable', '--no-hashes', '--output-file', str(exported)])
    installed = {d.metadata['Name'].lower().replace('_', '-') for d in metadata.distributions()}
    installed.update(d.metadata['Name'].lower().replace('_', '-')
                     for d in metadata.distributions(path=[str(supplemental)]))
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
    work_modules.mkdir()
    if required:
        run('work-module-install', [UV, 'pip', 'install', '--no-deps', '--target', str(work_modules),
            '--constraint', str(constraints), '--requirements', str(remaining)])
    sources = {}
    for name, (repo, revision) in WORK_SOURCES.items():
        source = checkout('work-' + name, repo, revision)
        files = subprocess.check_output(['git', '-C', str(source), 'ls-files', '-z']).decode().split('\0')
        assert not subprocess.check_output(['git', '-C', str(source), 'diff', '--name-only', 'HEAD'])
        sources[name] = {'export': str(source), 'commit': revision,
            'files': {p: sha(source / p) for p in files if p and (source / p).is_file()}}
    save('work-sources.json', sources)
    source = checkout('gemini', 'amplifier-module-provider-gemini', FIXED)
    loop_source = checkout('streaming', 'amplifier-module-loop-streaming', STREAMING_FIXED)
    assert sha(source / 'amplifier_module_provider_gemini/__init__.py') == GEMINI_SHA256
    assert sha(loop_source / 'amplifier_module_loop_streaming/__init__.py') == STREAMING_SHA256
    target = ROOT / '.gemini-installed-fixed'
    loop_target = ROOT / '.streaming-installed-fixed'
    for name, repo, revision, destination in (
        ('gemini', 'amplifier-module-provider-gemini', FIXED, target),
        ('streaming', 'amplifier-module-loop-streaming', STREAMING_FIXED, loop_target)):
        run(name + '-install', [UV, 'pip', 'install', '--no-deps', '--target', str(destination),
            'git+https://github.com/microsoft/' + repo + '@' + revision])
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (
        target, loop_target, supplemental, work_modules, ROOT))),
        AMPLIFIER_TEST_GEMINI_WIRE='1', AMPLIFIER_TEST_NEON_WORK='1',
        UNIFIED_WORK_MEDIA_SOURCES=str(OUT / 'work-sources.json'),
        UNIFIED_RUNTIME_PYTHON=sys.executable, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')
    groups = {name: (targets, ROOT) for name, targets in GROUPS.items()}
    save('selectors.json', {name: {'cwd': str(cwd), 'args': targets} for name, (targets, cwd) in groups.items()})
    save('provider-tests.json', {p: sha(source / p) for p in PROVIDER_TESTS + ['tests/conftest.py']})
    for name, (targets, cwd) in groups.items():
        evidence = OUT / (name + '-evidence')
        evidence.mkdir()
        try:
            code = run(name, [sys.executable, '-P', '-c', BOOTSTRAP,
                str(target), str(source), str(loop_target), str(loop_source), str(evidence), str(cwd),
                json.dumps({'amplifier_module_provider_gemini': GEMINI_SHA256,
                            'amplifier_module_loop_streaming': STREAMING_SHA256}),
                '-p', 'pytest_asyncio.plugin', '-p', 'no:cacheprovider',
                '-o', 'asyncio_mode=' + ('auto' if cwd == ROOT else 'strict'),
                '-v', '--tb=short', '-ra', '--basetemp=' + str(temporary / name),
                '--junitxml=' + str(OUT / (name + '.xml')), *targets],
                env={**env, 'NEON_TEST_EVIDENCE': str(evidence)}, cwd=cwd, check=False)
            outcome['results'][name] = result(name, code)
        except subprocess.TimeoutExpired as error:
            outcome['results'][name] = {'passed': False, 'timeoutSeconds': error.timeout}
        save('comparison.json', outcome)
    outcome['passed'] = all(row['passed'] for row in outcome['results'].values())
    save('comparison.json', outcome)
    assert outcome['passed'], outcome['results']


if __name__ == '__main__':
    main()
