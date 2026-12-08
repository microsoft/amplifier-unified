"""Original packaged Windows bytes reach publication without a legacy rebuild."""
import base64
import copy
import hashlib
import json
from pathlib import Path
import shutil
import sys
import zipfile

import pytest
import yaml

from test_consumer_release_handoff import handoff, application, policy, VERSION, SOURCE
from test_windows_packaged_release import built, release as windows, SCRIPTS, consumer_plan, sources
from test_windows_consumer_scan import clean_scan
from test_consumer_native_qualification import input_fixture, application_qualification


@pytest.fixture
def retained(tmp_path, built, monkeypatch):
    setup, archive, report, save, _ = built
    dist, app, github = application(tmp_path)
    root = policy(tmp_path / 'source', ['windows-x86_64'])
    worker = root / 'amplifier_web/runtime_deps/pyproject.toml'
    worker.parent.mkdir(parents=True); worker.write_text('original worker declaration')
    evidence = tmp_path / 'app-work/host-resolution'
    # application() retains the original host resolution in this directory.
    if not evidence.exists():
        evidence = tmp_path / 'original-host-resolution'
    selected = {'schemaVersion': 1, 'kind': 'runtime-update', 'version': VERSION, 'source': SOURCE,
                'application': {'runId': '100', 'source': SOURCE, 'attempt': 1},
                'hosts': [{'target': 'windows-x86_64', 'frozenArtifact': 'consumer-frozen-sources',
                           'host': {'runId': '101', 'source': 'b' * 40, 'attempt': 1}}]}
    # Bind the synthetic sealed manifest to this fixture's real original wheel.
    with zipfile.ZipFile(archive) as z:
        content = {name: z.read(name) for name in z.namelist()}
    manifest = json.loads(content['bundle.json'])
    manifest['build_inputs']['wheels'][0]['sha256'] = app['distributions'][f'amplifier_unified-{VERSION}-py3-none-any.whl']
    raw = json.dumps(manifest).encode(); content['bundle.json'] = raw
    with zipfile.ZipFile(archive, 'w') as z:
        for name, data in content.items(): z.writestr(name, data)
    plan = json.loads((setup / windows.PLAN).read_bytes())
    plan['delivery'].update(sha256=handoff.sha(archive), manifestSha256=hashlib.sha256(raw).hexdigest())
    plan['bytes'] = archive.stat().st_size
    (setup / windows.PLAN).write_bytes(consumer_plan(plan))
    report.update(archiveSha256=plan['delivery']['sha256'], manifestSha256=plan['delivery']['manifestSha256'],
                  planSha256=handoff.sha(setup / windows.PLAN))
    report['buildInputs'] = {name: {'bytes':len(data), 'sha256':hashlib.sha256(data).hexdigest()}
        for name,data in sources(SCRIPTS,consumer=plan,command=(setup/'amplifier-unified.exe').read_bytes()).items()}
    save(); (setup/'windows-defender-scan.json').rename(setup/'original-scan.json'); clean_scan(setup, archive)
    producer = tmp_path / 'producer'; (producer / 'archive').mkdir(parents=True)
    shutil.copyfile(archive, producer / 'archive' / archive.name)
    # The real producer retains its sidecar, locked inputs and independent
    # packaged-runtime probe alongside the Windows-specific Setup evidence.
    _, native = input_fixture(producer, manifest)
    assert native['manifestSha256'] == plan['delivery']['manifestSha256']
    assert native['runtime'] == report['qualification']
    shutil.copytree(setup, producer / 'windows-setup')
    scripts = producer / 'producer-scripts'; scripts.mkdir()
    for name in handoff.WINDOWS_SOURCES: shutil.copyfile(SCRIPTS / name, scripts / name)
    (producer/'producer-scripts.json').write_text(json.dumps({'schema':1,'source':'b'*40,'directory':'producer-scripts','files':[
        {'file':name,'path':'scripts/'+name,'bytes':(scripts/name).stat().st_size,'sha256':handoff.sha(scripts/name),
         'gitBlob':hashlib.sha1(b'blob '+str((scripts/name).stat().st_size).encode()+b'\0'+(scripts/name).read_bytes()).hexdigest()}
        for name in handoff.WINDOWS_SOURCES]}))
    candidate = {'target': 'windows-x86_64', 'source': SOURCE, 'version': VERSION,
                 'sha256': handoff.sha(archive), 'manifestSha256': plan['delivery']['manifestSha256'],
                 'qualification': native}
    (producer / 'candidate.json').write_text(json.dumps(candidate))
    frozen = tmp_path / 'frozen'; frozen.mkdir()
    (frozen / 'frozen-sources.json').write_text('{}\n'); (frozen / 'runtime-seed.lock').write_text('original lock\n')
    inputs = {'schema_version': 1, 'source': SOURCE, 'producerSource': 'b'*40,
              'appWheelSha256': app['distributions'][f'amplifier_unified-{VERSION}-py3-none-any.whl'],
              'hostGraphSha256': app['graphSha256'], 'workerDeclarationSha256': handoff.sha(worker),
              'runtimeLockSha256': 'c'*64, 'frozenSourcesSha256': handoff.sha(frozen/'frozen-sources.json'),
              'sharedRuntimeLockSha256': handoff.sha(frozen/'runtime-seed.lock')}
    (frozen/'producer-inputs.json').write_text(json.dumps(inputs))
    (producer/'producer-inputs.json').write_text(json.dumps({**inputs,'target':'windows-x86_64'}))
    github.originals.update({'consumer-host-windows-x86_64':producer, 'consumer-frozen-sources':frozen})
    class SourceGithub(handoff.Github):
        def json(self, endpoint):
            assert endpoint.endswith('?ref='+'b'*40)
            name = endpoint.split('/scripts/')[1].split('?')[0]; data=(SCRIPTS/name).read_bytes()
            return {'path':'scripts/'+name, 'encoding':'base64', 'size':len(data),
                    'sha':hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest(),
                    'content':base64.b64encode(data).decode()}
    github.source_files=SourceGithub().source_files
    qualification=application_qualification(root,evidence,SOURCE,VERSION,monkeypatch)
    qualified=[]
    qualify_windows=handoff.qualify_windows
    def qualify(path, **kwargs):
        assert json.loads(path.read_bytes())['qualification']['probe']['stage']=='complete'
        assert kwargs['qualification']==qualification
        qualified.append(path)
        return qualify_windows(path, **kwargs)
    monkeypatch.setattr(handoff,'qualify_windows',qualify)
    return root, dist, app, github, selected, evidence, qualification, qualified


def assemble(retained, tmp_path):
    root,dist,app,github,selected,evidence,q,_=retained
    work=tmp_path/'handoff';work.mkdir()
    return handoff.assemble(selected,root=root,dist=dist,work=work,github=github,
                            application_proof=app,evidence=evidence,qualification=q)


def test_original_windows_setup_is_verified_and_private_inputs_are_not_public(retained,tmp_path,monkeypatch):
    root,dist,app,github,selected,_,_,qualified=retained
    originals={p.name: p.read_bytes() for p in (github.originals['consumer-host-windows-x86_64']/'windows-setup').iterdir() if p.is_file()}
    receipt=assemble(retained,tmp_path)
    assert len(qualified)==1
    public=handoff.verify_delivery(dist,receipt,root=root)
    assert [p.name for p in public]==list(handoff.windows_names(VERSION))
    assert all(p.read_bytes()==originals[p.name] for p in public)
    assert (dist/'amplifier-unified.exe').is_file()
    assert (dist/'windows-defender-scan.json').is_file()
    assert (dist/windows.COMMAND_SOURCE).is_file()
    assert not any('signed-host' in request[3] for request in github.reads)
    # Producer and application sources deliberately differ; compiler uses original producer.
    assert receipt['nativeDelivery']['producers'][0]['compilerSources']['source']=='b'*40
    graph_proof=receipt['nativeDelivery']['producers'][0]['graphQualification']
    assert graph_proof['record']==json.loads((github.originals['consumer-host-windows-x86_64']/'candidate.json').read_bytes())['qualification']
    assert set(graph_proof['files'])=={'manifest.json','materialization.json','wheel-receipts.json','uv.lock'}
    import release as publisher
    monkeypatch.setattr(publisher,'run',lambda *a,**k:pytest.fail('must not invoke legacy online verifier'))
    assert publisher.consumer_assets(Path(__file__).parents[1],dist,VERSION,SOURCE)==[]


@pytest.mark.parametrize('changed',['source','scan','command','extra','kind','retarget','preview'])
def test_changed_private_or_public_windows_evidence_refuses(retained,tmp_path,changed):
    root,dist,*_=retained
    receipt=assemble(retained,tmp_path)
    if changed=='source': (dist/handoff.WINDOWS_SOURCE_DIR/'windows_consumer_command.cs').write_text('changed')
    elif changed=='scan': (dist/'windows-defender-scan.json').write_text('{}')
    elif changed=='command': (dist/'amplifier-unified.exe').write_bytes(b'MZ changed')
    elif changed=='extra':
        (dist/'other.exe').write_bytes(b'MZother')
        receipt['nativeDelivery']['assets'].append({'name':'other.exe','sha256':handoff.sha(dist/'other.exe'),'target':'windows-x86_64','kind':'windows-setup'})
    elif changed=='kind': receipt['nativeDelivery']['assets'][0]['kind']='mac-host-receipt'
    elif changed=='retarget': receipt['nativeDelivery']['assets'][0]['target']='darwin-aarch64'
    else:
        p=dist/windows.PLAN;value=json.loads(p.read_bytes());value['kind']='windows-consumer-preview';p.write_text(json.dumps(value))
        receipt['nativeDelivery']['assets'][2]['sha256']=handoff.sha(p)
    with pytest.raises((ValueError,KeyError)):
        handoff.verify_delivery(dist,receipt,root=root)


def test_complete_windows_selection_skips_preview_build_download_and_verification():
    workflow=yaml.load((Path(__file__).parents[1]/'.github/workflows/release.yml').read_text(),Loader=yaml.BaseLoader)
    jobs=workflow['jobs']
    assert "needs.prepare.outputs.windows_complete != 'true'" in jobs['windows-consumer']['if']
    for step in jobs['release']['steps']:
        if step.get('with',{}).get('name')=='windows-consumer' or 'verify-consumer --evidence' in step.get('run',''):
            assert "needs.prepare.outputs.windows_complete != 'true'" in step['if']
    assembly=next(s for s in jobs['release']['steps'] if 'consumer_release_handoff.py assets' in s.get('run',''))
    assert '--candidate "$RELEASE_CANDIDATE" --receipts' in assembly['run']
    assert "needs.prepare.result == 'success'" in jobs['release']['if']


@pytest.fixture
def corrected_setup(retained, tmp_path):
    """A separate synthetic compiler run, never a native acceptance claim."""
    _, _, _, github, selected, *_ = retained
    original = github.originals['consumer-host-windows-x86_64']
    corrected = tmp_path / 'corrected-setup'
    setup = corrected / 'windows-setup'
    scripts = corrected / 'producer-scripts'
    shutil.copytree(original / 'windows-setup', setup)
    shutil.copytree(original / 'producer-scripts', scripts)
    compiler_input = scripts / 'windows_bootstrap_native.cs'
    compiler_input.write_bytes(compiler_input.read_bytes() + b'\n// separate corrected compiler source\n')
    report = json.loads((setup / windows.REPORT).read_bytes())
    executable = setup / windows.names(VERSION)
    executable.write_bytes(b'MZ corrected synthetic Setup')
    (setup / windows.STABLE).write_bytes(executable.read_bytes())
    report['exe'] = {'name': executable.name, 'bytes': executable.stat().st_size, 'sha256': handoff.sha(executable)}
    plan = json.loads((setup / windows.PLAN).read_bytes())
    report['buildInputs'] = {name: {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
        for name, raw in sources(scripts, consumer=plan, command=(setup / 'amplifier-unified.exe').read_bytes()).items()}
    (setup / windows.REPORT).write_text(json.dumps(report))
    (setup / windows.SUMS).write_text(''.join(f'{handoff.sha(setup/name)}  {name}\n'
        for name in handoff.windows_names(VERSION)[:-1]))
    (setup / 'windows-defender-scan.json').unlink()
    archive = next((original / 'archive').glob('*.zip'))
    clean_scan(setup, archive)
    record = json.loads((original / 'producer-scripts.json').read_bytes())
    record['source'] = 'c' * 40
    for row in record['files']:
        raw = (scripts / row['file']).read_bytes()
        row.update(bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                   gitBlob=hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest())
    (corrected / 'producer-scripts.json').write_text(json.dumps(record))
    selected['hosts'][0]['setup'] = {'runId': '103', 'source': 'c' * 40, 'attempt': 1}
    original_host = {'repository': handoff.UNIFIED, **selected['hosts'][0]['host'],
        'workflow': '.github/workflows/consumer-host-candidates.yml', 'artifact': 'consumer-host-windows-x86_64',
        'artifactId': 123, 'transportSha256': 'f' * 64}
    receipt = {'schemaVersion': 1, 'kind': 'windows-setup-candidate', 'target': 'windows-x86_64',
        'source': SOURCE, 'version': VERSION,
        'producer': {'repository': handoff.UNIFIED, **selected['hosts'][0]['setup']},
        'originalHost': original_host, 'archiveUnchanged': True,
        'archive': {'name': archive.name, 'sha256': handoff.sha(archive), 'manifestSha256': report['manifestSha256']},
        'setupFiles': {name: handoff.sha(setup / name) for name in handoff.windows_setup_files(VERSION)}}
    (corrected / handoff.WINDOWS_SETUP_RECEIPT).write_text(json.dumps(receipt))
    github.originals[handoff.WINDOWS_SETUP_ARTIFACT] = corrected

    class SourceGithub(handoff.Github):
        def json(self, endpoint):
            assert endpoint.endswith('?ref=' + 'c' * 40)
            name = endpoint.split('/scripts/')[1].split('?')[0]
            raw = (scripts / name).read_bytes()
            return {'path': 'scripts/' + name, 'encoding': 'base64', 'size': len(raw),
                    'sha': hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest(),
                    'content': base64.b64encode(raw).decode()}
    github.source_files = SourceGithub().source_files
    return retained, corrected, receipt


def test_separate_setup_preserves_original_payload_frozen_graph_and_producer(corrected_setup, tmp_path):
    retained, corrected, setup_receipt = corrected_setup
    root, dist, _, github, selected, *_ = retained
    original = github.originals['consumer-host-windows-x86_64']
    frozen = github.originals['consumer-frozen-sources']
    before = {path: path.read_bytes() for folder in (original, frozen)
              for path in folder.rglob('*') if path.is_file()}
    assert handoff.selection(json.dumps(selected), root=root, source=SOURCE, version=VERSION) == selected
    receipt = assemble(retained, tmp_path)
    proof = receipt['nativeDelivery']['producers'][0]
    assert proof['host'] == setup_receipt['originalHost']
    assert proof['frozen']['runId'] == proof['host']['runId'] == '101'
    assert proof['setup']['runId'] == '103'
    assert proof['compilerSources']['source'] == 'c' * 40
    assert proof['inputs'] == json.loads((original / 'producer-inputs.json').read_bytes())
    assert proof['collectionInputs'] == json.loads((frozen / 'producer-inputs.json').read_bytes())
    assert proof['graphQualification']['record'] == json.loads((original / 'candidate.json').read_bytes())['qualification']
    archive = next((original / 'archive').glob('*.zip'))
    assert (dist / archive.name).read_bytes() == archive.read_bytes()
    assert (dist / archive.with_suffix('.manifest.json').name).read_bytes() == archive.with_suffix('.manifest.json').read_bytes()
    assert (dist / windows.names(VERSION)).read_bytes() == (corrected / 'windows-setup' / windows.names(VERSION)).read_bytes()
    assert (dist / windows.names(VERSION)).read_bytes() != (original / 'windows-setup' / windows.names(VERSION)).read_bytes()
    assert all(path.read_bytes() == raw for path, raw in before.items())
    assert [p.name for p in handoff.verify_delivery(dist, receipt, root=root)] == [
        *handoff.windows_names(VERSION), handoff.WINDOWS_SETUP_RECEIPT]
    assert len([r for r in github.reads if r[3] == handoff.WINDOWS_SETUP_ARTIFACT]) == 1


@pytest.mark.parametrize('change', ['original-run', 'original-attempt', 'original-source', 'original-artifact',
    'original-transport', 'payload', 'manifest', 'producer', 'old-scan', 'compiler'])
def test_separate_setup_refuses_other_originals_payloads_compilers_or_scans(corrected_setup, tmp_path, change):
    retained, corrected, receipt = corrected_setup
    setup = corrected / 'windows-setup'
    if change == 'original-run': receipt['originalHost']['runId'] = '102'
    elif change == 'original-attempt': receipt['originalHost']['attempt'] = 2
    elif change == 'original-source': receipt['originalHost']['source'] = 'd' * 40
    elif change == 'original-artifact': receipt['originalHost']['artifactId'] = 124
    elif change == 'original-transport': receipt['originalHost']['transportSha256'] = 'd' * 64
    elif change == 'payload': receipt['archive']['sha256'] = 'd' * 64
    elif change == 'manifest': receipt['archive']['manifestSha256'] = 'd' * 64
    elif change == 'producer': receipt['producer']['source'] = 'b' * 40
    elif change == 'old-scan':
        original = retained[3].originals['consumer-host-windows-x86_64']
        shutil.copyfile(original / 'windows-setup/windows-defender-scan.json', setup / 'windows-defender-scan.json')
        receipt['setupFiles']['windows-defender-scan.json'] = handoff.sha(setup / 'windows-defender-scan.json')
    else:
        path = corrected / 'producer-scripts/windows_bootstrap_native.cs'
        path.write_bytes(path.read_bytes() + b'// changed after compilation\n')
    (corrected / handoff.WINDOWS_SETUP_RECEIPT).write_text(json.dumps(receipt))
    with pytest.raises(ValueError):
        assemble(retained, tmp_path)
    assert not (retained[1] / 'complete-hosts.json').exists()


@pytest.mark.parametrize('change', ['none', 'host-digest', 'frozen-digest', 'host-bytes',
                                    'frozen-bytes', 'missing-host', 'missing-digest'])
def test_windows_group_assembly_binds_actual_declaration_and_original_frozen_inputs(retained, tmp_path, change):
    root, dist, app, github, selected, *_ = retained
    chosen = selected['hosts'][0]
    chosen.pop('frozenArtifact')  # New Windows selection has no legacy fallback.
    host = github.originals['consumer-host-windows-x86_64']
    frozen = github.originals.pop('consumer-frozen-sources')
    github.originals['consumer-frozen-sources-windows'] = frozen
    declaration = Path(__file__).parents[1] / 'components/consumer-runtime.windows.configuration.json'
    raw = declaration.read_bytes()
    checksum = hashlib.sha256(raw).hexdigest()
    for folder in (host, frozen):
        (folder / 'runtime-configuration.json').write_bytes(raw)
        path = folder / 'producer-inputs.json'
        record = json.loads(path.read_bytes())
        record['configurationSha256'] = checksum
        path.write_text(json.dumps(record))
    if change in {'host-digest', 'frozen-digest', 'missing-digest'}:
        folders = (host, frozen) if change == 'missing-digest' else (host if change == 'host-digest' else frozen,)
        for folder in folders:
            path = folder / 'producer-inputs.json'; record = json.loads(path.read_bytes())
            record['configurationSha256'] = None if change == 'missing-digest' else '0' * 64
            path.write_text(json.dumps(record))
    elif change in {'host-bytes', 'frozen-bytes'}:
        (host if change == 'host-bytes' else frozen).joinpath('runtime-configuration.json').write_text('{}')
    elif change == 'missing-host':
        (host / 'runtime-configuration.json').unlink()
    if change != 'none':
        with pytest.raises((ValueError, FileNotFoundError)):
            assemble(retained, tmp_path)
        assert not any(p.name.endswith('.zip') for p in dist.iterdir())
        return
    result = assemble(retained, tmp_path)
    proof = result['nativeDelivery']['producers'][0]
    assert proof['frozenArtifact'] == proof['frozen']['artifact'] == 'consumer-frozen-sources-windows'
    assert proof['inputs']['configurationSha256'] == proof['collectionInputs']['configurationSha256'] == checksum
    handoff.verify_delivery(dist, result, root=root)
    for key in ('inputs', 'collectionInputs'):
        changed = copy.deepcopy(result)
        changed['nativeDelivery']['producers'][0][key]['configurationSha256'] = '1' * 64
        with pytest.raises(ValueError, match='configuration identities differ'):
            handoff.verify_delivery(dist, changed, root=root)
    changed = copy.deepcopy(result)
    changed['nativeDelivery']['producers'][0]['frozen']['artifact'] = 'consumer-frozen-sources'
    with pytest.raises(ValueError, match='producer identity changed'):
        handoff.verify_delivery(dist, changed, root=root)
