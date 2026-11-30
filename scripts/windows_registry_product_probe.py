#!/usr/bin/env python3
"""Exercise installed candidate registry policy with retained public inputs.

Run with the newly selected app's Python (-I), never the producer's app modules.
This helper makes no resolver, network, service or provider call. Its caller owns
ordinary native no-index lock/sync between the three explicit phases.
"""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tomllib
import types
import zipfile

CORE_SHA = 'a784e9f0382c471794e429818d9e55360625523bc62c54cae56be172364c936c'
CORE_FILE = 'amplifier_core-2.0.2-cp311-abi3-win_amd64.whl'


def digest(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def save(path, value):
    with Path(path).open('x', encoding='utf-8') as stream:
        json.dump(value, stream, indent=2)
        stream.write('\n')


def without_candidate_pin(content, registry, environments):
    data = tomllib.loads(content.decode())
    values = data['tool']['uv']['override-dependencies']
    pins = [value for value in values if registry.core_requirements([value])]
    if pins != ['amplifier-core==2.0.2']:
        raise ValueError('Expected exactly the retained checked Core pin')
    values.remove(pins[0])
    restored = ('\n'.join(json.dumps(k)+' = '+environments.toml_value(v) for k,v in data.items())+'\n').encode()
    if registry.open_policy(restored) != '2.0.2':
        raise ValueError('The restored original open policy differs')
    return restored


def identity(expected_source):
    import amplifier_web
    root = Path(amplifier_web.__file__).parent
    stamp = json.loads((root/'release-source.json').read_bytes())
    if stamp.get('revision') != expected_source:
        raise ValueError('Product probe imported another application source')
    return {'source': expected_source, 'loadedFiles': {
        name:digest(root/name) for name in ('runtime_registry_updates.py','runtime_environment.py','runtime_qualification.py')}}


def prepare(args, registry, environments):
    original = (args.fixture/'pyproject.toml').read_bytes()
    content = without_candidate_pin(original, registry, environments)
    authority = args.output/'prior-official-policy';authority.mkdir()
    project = authority/'project';project.mkdir()
    receipt = authority/'receipt';receipt.mkdir()
    (project/'pyproject.toml').write_bytes(content)
    shutil.copyfile(args.fixture/'uv.lock',project/'uv.lock')
    shutil.copyfile(args.fixture/'uv.lock',receipt/'runtime.lock')
    (receipt/'runtime.toml').write_bytes(content)
    (receipt/'runtime-base.toml').write_bytes(content)
    prior = json.loads((args.fixture/'installed-source-graph.json').read_bytes())['packages']
    prior_core = [row for row in prior if row['name']=='amplifier-core']
    if prior_core != [{'name':'amplifier-core','version':'2.0.2'}]:
        raise ValueError('Retained installed Core graph differs from original registry identity')
    save(receipt/'runtime-installed.json',prior_core)
    managed = registry.managed_source(project,receipt,content,prior_core,environments.declared_manifest())
    if not managed or not managed.get('registryManaged'):
        raise ValueError('Original official Core was not recognized as app-managed')
    prepared,expected = registry.prepare_manifest(content,[{'package':registry.CORE,**managed}],[])
    if prepared != original:
        raise ValueError('Actual prepare_manifest changed the exact retained candidate inputs')
    # Authority must come from the prior PyPI lock, not the candidate's local path.
    artifact = next((r for r in expected[registry.CORE].get('officialArtifacts',[]) if r.get('filename')==CORE_FILE),None)
    if not artifact or artifact.get('sha256') != CORE_SHA:
        raise ValueError('Expected original official Core artifact authority was not carried')
    if (args.project/'pyproject.toml').read_bytes() != prepared:
        raise ValueError('Native worker input differs from the product-prepared candidate')
    save(args.output/'product-policy.json',expected)
    (args.output/'unprepared-policy.toml').write_bytes(content)
    save(args.output/'product-prepare.json',{'ok':True,**identity(args.source),
        'priorCore':prior_core,'priorOfficialLockSha256':digest(args.fixture/'uv.lock'),
        'preparedManifestSha256':digest(args.project/'pyproject.toml'),'coreArtifact':artifact})


def verify_lock(args, registry):
    policy=json.loads((args.output/'product-policy.json').read_bytes())
    registry.verify_candidate(args.project,policy)
    # Original published validator must refuse this same honest local lock.
    with zipfile.ZipFile(args.previous_wheel) as wheel:
        raw=wheel.read('amplifier_web/runtime_registry_updates.py')
    old=types.ModuleType('previous_official_registry_policy');old.__package__='amplifier_web'
    exec(compile(raw,'previous-published-runtime_registry_updates.py','exec'),old.__dict__)
    legacy={registry.CORE:{k:policy[registry.CORE][k] for k in ('version','registry')}}
    try:
        old.verify_candidate(args.project,legacy)
    except ValueError as error:
        old_refusal={'type':type(error).__name__,'message':str(error)}
    else:
        raise ValueError('Previous published product did not reproduce its local-registry refusal')
    save(args.output/'product-lock.json',{'ok':True,**identity(args.source),
        'candidateLockSha256':digest(args.project/'uv.lock'),'previousSourceRefused':old_refusal,
        'previousValidatorSha256':hashlib.sha256(raw).hexdigest()})


def verify_installed(args, registry, environments):
    from amplifier_web.runtime_qualification import installed_graph
    policy=json.loads((args.output/'product-policy.json').read_bytes())
    graph=installed_graph(args.project)
    registry.verify_candidate(args.project,policy,graph=graph)
    receipt=args.output/'final-runtime-receipt';receipt.mkdir()
    content=(args.output/'unprepared-policy.toml').read_bytes()
    for source,target in [('pyproject.toml','runtime.toml'),('uv.lock','runtime.lock')]:
        shutil.copyfile(args.project/source,receipt/target)
    (receipt/'runtime-base.toml').write_bytes(content)
    save(receipt/'runtime-installed.json',graph)
    save(receipt/registry.RECEIPT,policy)
    managed=registry.managed_source(args.project,receipt,content,graph,environments.declared_manifest())
    if not managed or managed.get('registryManaged') is not True or managed.get('current')!='2.0.2':
        raise ValueError('Final actual graph lost official Core management through local delivery')
    lock=tomllib.loads((args.project/'uv.lock').read_text())
    core=next(r for r in lock['package'] if r['name']==registry.CORE)
    if set(core['source'])!={'registry'} or core['source']['registry']==registry.INDEX:
        raise ValueError('Qualification did not exercise the actual local-registry lock representation')
    wheel_paths=[Path(row['path']) for row in core.get('wheels',[]) if 'path' in row]
    if len(wheel_paths)!=1 or wheel_paths[0].name!=CORE_FILE or digest(wheel_paths[0])!=CORE_SHA:
        raise ValueError('The native resolver did not select the exact official Core bytes')
    negative=args.output/'altered-core';negative.mkdir()
    altered=negative/CORE_FILE;shutil.copyfile(wheel_paths[0],altered)
    with altered.open('ab') as stream:stream.write(b'\x00deliberate-native-negative')
    altered_sha=digest(altered)
    core['source']={'registry':str(negative)};core['wheels']=[{'path':str(altered)}]
    (negative/'uv.lock').write_text('\n'.join(json.dumps(k)+' = '+environments.toml_value(v) for k,v in lock.items())+'\n')
    try:
        registry.verify_candidate(negative,policy,graph=graph)
    except ValueError as error:
        refusal={'type':type(error).__name__,'message':str(error),'alteredSha256':altered_sha}
    else:
        raise ValueError('Changed Core artifact crossed the actual product validator')
    finally:
        altered.unlink()
    # Recheck both actual bytes and acceptance after the independent negative.
    if digest(wheel_paths[0])!=CORE_SHA:
        raise ValueError('Original qualified delivery changed during the negative control')
    registry.verify_candidate(args.project,policy,graph=graph)
    save(args.output/'product-final.json',{'ok':True,**identity(args.source),'installedGraphCount':len(graph),
        'coreGraph':[r for r in graph if r['name']==registry.CORE],'managedSource':managed,
        'actualLocalSource':str(wheel_paths[0].parent),
        'coreSha256':CORE_SHA,'alteredArtifactRefused':refusal,'originalReverified':True,
        'packageInstallPerformedByProbe':False,'serviceStarted':False,'inferenceCalls':0})


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('phase',choices=['prepare','lock','installed'])
    for name in ('fixture','project','output','previous-wheel'):
        parser.add_argument('--'+name,type=Path,required=True)
    parser.add_argument('--source',required=True)
    args=parser.parse_args()
    from amplifier_web import runtime_registry_updates as registry,runtime_environment as environments
    identity(args.source)
    if args.phase=='prepare':prepare(args,registry,environments)
    elif args.phase=='lock':verify_lock(args,registry)
    else:verify_installed(args,registry,environments)


if __name__=='__main__':main()
