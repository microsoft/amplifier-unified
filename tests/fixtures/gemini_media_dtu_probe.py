"""Exact-source offline qualification in the ordinary prepared Python guest.

The maintained gemini-media-native outer owns guest stop/removal, independent
absence and dependency retirement. No baseline replay, packaging or live Google.
The default retains the full campaign; mcp-composition selects only its consumers
and the changed host bridge/policy boundaries, not a provider/producer replay.
"""
from __future__ import annotations

import argparse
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
    'skills': ('amplifier-bundle-skills', '509cabe8bd4aa6c54c54ca9d99e6b5ff79180632'),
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
    'fixed-work': ['tests/test_neon_work_count.py'],
    'fixed-media': ['tests/test_gemini_session_media.py'],
    'shared-fixtures': [
        'tests/test_tool_image_consumer_join.py', 'tests/test_ordinary_work_tool_images.py',
        'tests/test_compact_composer_openai.py::test_ordinary_and_compact_uploads_reach_the_same_openai_wire',
        'tests/test_new_chat_image_storage.py::test_ordinary_inline_provider_sees_only_the_same_admitted_composer_upload',
        'tests/test_question_attachments.py::test_question_answer_actual_loop_creates_native_provenance_and_pixels',
    ],
    # Direct Work fixture consumers, offline SDKs only; no native OpenAI campaign.
    'shared-work-sdk': ['tests/test_openai_work_tool_images.py', 'tests/test_legacy_composer_images.py'],
    'producer-inputs': ['tests/test_consumer_input_collection.py', 'tests/test_consumer_candidate_build.py'],
    'producer-publication': ['tests/test_consumer_desktop_inputs.py', 'tests/test_composition_publication.py'],
}
MCP_GROUPS = {
    **{name: GROUPS[name] for name in ('fixed-work', 'fixed-media', 'shared-fixtures', 'shared-work-sdk')},
    'mcp-host': [
        'tests/test_mcp_skills_host.py::test_ordinary_root_without_sources_or_retained_policy_needs_no_bridge',
        'tests/test_mcp_skills_host.py::test_late_work_wrapper_composes_without_executor_cycle_or_bypass',
        'tests/test_mcp_skills_host.py::test_actual_delegate_formatted_context_installs_policy_before_child_effect',
        'tests/test_mcp_skills_host.py::test_source_binding_rejects_cross_worker_forgery',
        'tests/test_mcp_skills_host.py::test_child_can_select_source_when_parent_has_none',
        'tests/test_mcp_skills_host.py::test_metadata_source_identity_needs_no_manifest_or_peer_rpc',
    ],
    'mcp-approval': ['tests/test_host_approvals.py::test_explicit_human_consent_marker_is_request_local'],
    # Keep the adjacent capacity/unrelated-bridge controls, not just new cases.
    'mcp-transport': ['tests/test_model_wait_transport.py'],
}
# Preimport the installed overlays before exposing the upstream tests namespace.
# Record identity in EVERY test process, not just a preparer's selection receipt.
BOOTSTRAP = '''import base64,hashlib,importlib,importlib.metadata as m,json,os,sys,tomllib
from pathlib import Path
from urllib.parse import parse_qs,urlsplit
provider_target,provider_source,loop_target,loop_source,output,cwd = [Path(sys.argv.pop(1)) for _ in range(6)]
expected = json.loads(sys.argv.pop(1))
imports={}
prepared = {
 'amplifier_module_tool_skills':'amplifier-module-tool-skills',
 'amplifier_module_tool_skills.mcp_policy':'amplifier-module-tool-skills',
 'amplifier_module_tool_delegate':'amplifier-module-tool-delegate',
 'amplifier_module_tool_mcp.connection':'amplifier-module-tool-mcp',
 'mcp':'mcp',
 'amplifier_foundation.session.media':'amplifier-foundation',
}
for name in dict.fromkeys(('amplifier_module_provider_gemini','google.genai','amplifier_foundation.session.media','amplifier_core','amplifier_module_context_managed','amplifier_module_context_simple','amplifier_module_loop_live','amplifier_module_loop_streaming','amplifier_web.surface_delivery','mcp.types',*prepared)):
 p=Path(importlib.import_module(name).__file__).resolve()
 imports[name]={'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()}
distributions=list(m.distributions())
def package(d):
 return {'name':d.metadata['Name'],'version':d.version,'location':str(d.locate_file('')),'source':json.loads(d.read_text('direct_url.json') or 'null')}
packages=[package(d) for d in distributions]
evidence={'imports':imports,'packages':packages,'preparedPackages':{}}
(output/'imports.json').write_text(json.dumps(evidence,indent=2,sort_keys=True)+'\\n')
# A duplicate dist-info entry is not proof of the package that supplied code.
# Join each imported file to its owning RECORD and reject an overlay for these
# already-prepared packages. mcp-types is also an explicit locked metadata check.
lock_bytes=Path('/workspace/uv.lock').read_bytes()
locked={row['name']:row for row in tomllib.loads(lock_bytes.decode())['package']}
evidence['lockSha256']=hashlib.sha256(lock_bytes).hexdigest()
for dist_name in sorted(set(prepared.values()) | {'mcp-types'}):
 candidates=[d for d in distributions if d.metadata['Name'].lower().replace('_','-')==dist_name
             and Path(d.locate_file('')).resolve().is_relative_to(Path(sys.prefix))]
 assert len(candidates)==1, (dist_name,[package(d) for d in candidates])
 d=candidates[0]
 files={Path(d.locate_file(f)).resolve():f for f in d.files or ()}
 row=locked[dist_name]
 assert d.version==row['version'], (dist_name,d.version,row)
 actual=package(d)
 actual['lockSource']=row['source']
 actual['modules']=[]
 for name,observation in imports.items():
  p=Path(observation['path'])
  if prepared.get(name)==dist_name:
   assert p.is_relative_to(Path(sys.prefix)) and p in files, (name,p,dist_name)
  if p not in files:
   continue
  recorded=files[p].hash
  assert recorded and recorded.mode=='sha256', (name,dist_name)
  digest=base64.urlsafe_b64encode(hashlib.sha256(p.read_bytes()).digest()).decode().rstrip('=')
  assert digest==recorded.value, (name,dist_name)
  observation['distribution']=dist_name
  actual['modules'].append(name)
 if 'git' in row['source']:
  source=urlsplit(row['source']['git'])
  direct=actual['source'] or {}
  assert direct.get('url')==source._replace(query='',fragment='').geturl(), (dist_name,direct,row)
  assert direct.get('vcs_info',{}).get('commit_id')==source.fragment, (dist_name,direct,row)
  assert direct.get('subdirectory','')==parse_qs(source.query).get('subdirectory',[''])[0], (dist_name,direct,row)
 evidence['preparedPackages'][dist_name]=actual
 (output/'imports.json').write_text(json.dumps(evidence,indent=2,sort_keys=True)+'\\n')
assert imports['mcp.types'].get('distribution') in {'mcp','mcp-types'}, imports['mcp.types']
skills=Path(json.loads(Path(os.environ['UNIFIED_WORK_MEDIA_SOURCES']).read_text())['skills']['export'])
skills_package=Path(imports['amplifier_module_tool_skills']['path']).parent
for name in ('amplifier_module_tool_skills','amplifier_module_tool_skills.mcp_policy'):
 p=Path(imports[name]['path'])
 assert p.read_bytes()==(skills/'modules/tool-skills/amplifier_module_tool_skills'/p.relative_to(skills_package)).read_bytes()
for name,target,source in (('amplifier_module_provider_gemini',provider_target,provider_source),('amplifier_module_loop_streaming',loop_target,loop_source)):
 p=Path(imports[name]['path'])
 assert p.is_relative_to(target), (name,p,target)
 assert imports[name]['sha256']==expected[name], (name,imports[name])
 assert p.read_bytes()==(source/name/'__init__.py').read_bytes()
evidence['verifiedBeforePytest']=True
(output/'imports.json').write_text(json.dumps(evidence,indent=2,sort_keys=True)+'\\n')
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
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scope', choices=('all', 'mcp-composition'), default='all')
    scope = parser.parse_args().scope
    selected = GROUPS if scope == 'all' else MCP_GROUPS
    assert sys.prefix == '/opt/unified-prepared/venv' and os.getuid() == 65534
    assert not any(os.environ.get(k) for k in (
        'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_APPLICATION_CREDENTIALS',
        'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GH_TOKEN', 'GITHUB_TOKEN'))
    assert not (OUT / 'comparison.json').exists(), 'Inspect the original attempt; do not replay it'
    outcome = {'fixed': FIXED, 'streaming': STREAMING_FIXED, 'results': {}, 'passed': False,
               'selectedScope': scope,
               'scope': 'Candidate-graph isolated source qualification; no installed-host or live Google claim'}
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
    inputs = {target.split('::')[0] for targets in selected.values() for target in targets}
    inputs.update(('pyproject.toml', 'uv.lock', 'tests/conftest.py',
        'tests/fixtures/gemini_media_dtu_probe.py', 'tests/fixtures/ordinary_work_image_fixture.py',
        'scripts/collect_consumer_inputs.py', 'scripts/consumer_desktop_inputs.py',
        'scripts/platform_release.py', 'scripts/release.py'))
    if scope == 'mcp-composition':
        inputs.update(('tests/fixtures/mcp_followup_server.py', 'tests/test_smart_tools.py',
            'tests/test_assignments.py', 'tests/test_collaborative_workspaces.py',
            'tests/test_model_admission_wait.py', 'amplifier_web/runtime.py',
            'amplifier_web/runtime_worker.py', 'amplifier_web/host/mcp_skills.py',
            'amplifier_web/host/children.py', 'amplifier_web/host/initialization.py',
            'amplifier_web/host/approvals.py', 'amplifier_web/app_guidance.py'))
    save('runtime.json', {'python': sys.executable, 'version': sys.version,
        'contract': json.loads(Path(os.environ['AMPLIFIER_TEST_CONTRACT']).read_text()),
        'modules': {d.metadata['Name']: d.version for d in metadata.distributions()},
        'inputSha256': {p: sha(ROOT / p) for p in sorted(inputs)}})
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
    groups = {'fixed-provider': (PROVIDER_TESTS + ['-m', 'not live', '--import-mode=importlib'], source)} if scope == 'all' else {}
    groups.update({name: (targets, ROOT) for name, targets in selected.items()})
    save('selectors.json', {name: {'cwd': str(cwd), 'args': targets} for name, (targets, cwd) in groups.items()})
    if scope == 'all':
        save('provider-tests.json', {p: sha(source / p) for p in PROVIDER_TESTS + ['tests/conftest.py']})
    for name, (targets, cwd) in groups.items():
        evidence = OUT / (name + '-evidence')
        evidence.mkdir()
        try:
            code = run(name, [sys.executable, '-B', '-P', '-c', BOOTSTRAP,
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
