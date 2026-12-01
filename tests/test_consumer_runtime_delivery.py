"""Original signed runtime provenance, without claiming real native signing."""
import importlib.util
import json
from pathlib import Path
import shutil
import zipfile

import pytest

from test_consumer_release_assets import candidate

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('runtime_delivery', ROOT / 'scripts/consumer_release_handoff.py')
handoff = importlib.util.module_from_spec(spec); spec.loader.exec_module(handoff)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def reseal_signed_fixture(folder):
    """Bind the synthetic signed archive/receipts after an intentional rebuild."""
    info = handoff.load(folder / 'SIGNED-HOST-INFO.json')
    archive = folder / 'archive' / info['archive']['name']
    manifest = folder / 'archive' / info['manifest']['name']
    with zipfile.ZipFile(archive) as original:
        contents = [(item, original.read(item)) for item in original.infolist() if item.filename != 'bundle.json']
    with zipfile.ZipFile(archive, 'w') as rebuilt:
        for item, body in contents:
            rebuilt.writestr(item, body)
        rebuilt.writestr('bundle.json', manifest.read_bytes())
    info['archive'].update(sha256=handoff.sha(archive), bytes=archive.stat().st_size)
    info['manifest']['sha256'] = handoff.sha(manifest)
    write(folder / 'SIGNED-HOST-INFO.json', info)
    notary = handoff.load(folder / 'NOTARY-HOST.json')
    notary['archive_sha256'] = handoff.sha(archive)
    write(folder / 'NOTARY-HOST.json', notary)
    candidate = handoff.load(folder / 'candidate.json')
    candidate.update(sha256=handoff.sha(archive), manifestSha256=handoff.sha(manifest))
    materialized = handoff.load(folder / 'inputs/materialization.json')
    materialized['lock_sha256'] = handoff.sha(folder / 'inputs/uv.lock')
    materialized['files']['wheel-receipts.json'] = handoff.sha(folder / 'inputs/wheel-receipts.json')
    write(folder / 'inputs/materialization.json', materialized)
    candidate['qualification'].update(manifestSha256=handoff.sha(manifest),
        materializationSha256=handoff.sha(folder / 'inputs/materialization.json'))
    from amplifier_web.app_component_graph import digest
    runtime = candidate['qualification']['runtime']
    runtime['componentDigest'] = digest(runtime['componentGraph'])
    write(folder / 'candidate.json', candidate)


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    dist, archive, _, selected = candidate(tmp_path)
    (dist / 'amplifier_unified-1.2.3.tar.gz').write_bytes(b'original source archive')
    (dist / 'SHA256SUMS').write_text(''.join(f'{handoff.sha(p)}  {p.name}\n' for p in sorted(dist.iterdir()) if p.name != 'SHA256SUMS'))
    source = 'a' * 40; target = 'darwin-aarch64'; producer = 'b' * 40; signer = 'c' * 40
    root = tmp_path / 'root'; root.mkdir()
    (root / 'pyproject.toml').write_text('[tool.amplifier.release]\nnative_delivery=true\nnative_targets=["darwin-aarch64"]\n')
    worker = root / 'amplifier_web/runtime_deps/pyproject.toml'; worker.parent.mkdir(parents=True); worker.write_text('worker declaration')
    app = {'runId': '11', 'source': source, 'attempt': 1}
    host = {'runId': '22', 'source': producer, 'attempt': 1}
    signed = {'runId': '33', 'source': signer, 'attempt': 1}
    value = {'schemaVersion': 1, 'kind': 'runtime-update', 'source': source, 'version': '1.2.3',
             'application': app, 'hosts': [{'target': target, 'host': host, 'signedHost': signed}]}
    evidence = tmp_path / 'host-resolution'; evidence.mkdir()
    from amplifier_web.app_component_graph import digest, requirements
    graph = [{'name': 'fixture-package', 'version': '1.0'}]
    write(evidence / 'resolution.json', {'ok': True, 'resolved': graph, 'graphSha256': digest(graph)})
    (evidence / 'qualified-overrides.txt').write_text(requirements(graph))
    (evidence / 'development.lock').write_text('original lock')
    proof = {**app, 'repository': handoff.UNIFIED, 'version': '1.2.3', 'artifact': 'release-distributions',
             'distributions': {p.name: handoff.sha(p) for p in dist.iterdir()},
             'graphSha256': digest(graph), 'hostEvidence': {n: handoff.sha(evidence / n) for n in handoff.HOST_FILES}}
    frozen = tmp_path / 'frozen'; frozen.mkdir()
    write(frozen / 'frozen-sources.json', {'git+https://github.com/example/bundle@main': 'd' * 40})
    (frozen / 'runtime-seed.lock').write_text('original seed lock')
    inputs = {'schema_version': 1, 'source': source, 'target': target,
              'appWheelSha256': handoff.sha(dist / 'amplifier_unified-1.2.3-py3-none-any.whl'),
              'hostGraphSha256': digest(graph), 'workerDeclarationSha256': handoff.sha(worker),
              'runtimeLockSha256': 'e' * 64,
              'frozenSourcesSha256': handoff.sha(frozen / 'frozen-sources.json'),
              'sharedRuntimeLockSha256': handoff.sha(frozen / 'runtime-seed.lock')}
    write(frozen / 'producer-inputs.json', {**inputs, 'target': 'linux-x86_64',
          'frozenSourcesSha256': None, 'sharedRuntimeLockSha256': None})
    hostdir = tmp_path / 'host'; hostdir.mkdir(); write(hostdir / 'producer-inputs.json', inputs)
    from test_consumer_native_qualification import input_fixture, application_qualification
    manifest = json.loads((tmp_path / 'payload/bundle.json').read_bytes())
    _, native = input_fixture(hostdir, manifest, work=True)
    write(hostdir / 'candidate.json', {'source': source, 'version': '1.2.3', 'target': target,
                                     'manifestSha256': native['manifestSha256'], 'qualification': native})
    qualification = application_qualification(root, evidence, source, '1.2.3', monkeypatch)
    signeddir = tmp_path / 'signed'; (signeddir / 'archive').mkdir(parents=True)
    shutil.copyfile(archive, signeddir / 'archive' / archive.name)
    manifest_name = archive.name.removesuffix('.zip') + '.manifest.json'
    shutil.copyfile(hostdir / 'archive' / manifest_name, signeddir / 'archive' / manifest_name)
    shutil.copytree(hostdir / 'inputs', signeddir / 'inputs')
    shutil.copyfile(hostdir / 'candidate.json', signeddir / 'candidate.json')
    info = {'schema_version': 1, 'product': 'amplifier-unified', 'source': source, 'version': '1.2.3', 'target': target,
            'producer': {'repository': handoff.MAC, 'revision': signer, 'run_id': '33'},
            'original_inputs': {'repository': handoff.UNIFIED, 'source': source, 'run_id': '22'},
            'signing': {'kind': 'DeveloperID', 'nativeSignaturesVerified': True, 'notarized': True,
                        'archiveUnchanged': True, 'notary_request_id': 'fixture-notary'},
            'qualification': {'firstChatNetworkBlocked': True},
            'archive': {'name': archive.name, 'sha256': handoff.sha(archive), 'bytes': archive.stat().st_size},
            'manifest': {'name': manifest_name, 'sha256': handoff.sha(signeddir / 'archive' / manifest_name)}}
    write(signeddir / 'SIGNED-HOST-INFO.json', info)
    write(signeddir / 'NOTARY-HOST.json', {'status': 'Accepted', 'archiveUnchanged': True,
          'request_id': 'fixture-notary', 'archive_sha256': handoff.sha(archive)})
    reseal_signed_fixture(signeddir)
    info = handoff.load(signeddir / 'SIGNED-HOST-INFO.json')
    class OriginalArtifacts:
        def artifact(self, repository, chosen, *, workflows, name, destination):
            original = frozen if name == 'consumer-frozen-sources' else signeddir if repository == handoff.MAC else hostdir
            shutil.copytree(original, destination)
            return {**chosen, 'repository': repository, 'artifact': name,
                    'workflow': '.github/workflows/' + workflows[0], 'artifactId': 123,
                    'transportSha256': 'f' * 64}
    work = tmp_path / 'work'; work.mkdir()
    return dict(value=value, root=root, dist=dist, work=work, github=OriginalArtifacts(), application_proof=proof,
                evidence=evidence, qualification=qualification), info, inputs, signeddir, hostdir, frozen


def test_update_only_uses_original_signed_host_and_frozen_inputs_without_new_setup(prepared):
    args, _, _, _, _, _ = prepared
    chosen = handoff.selection(json.dumps(args['value']), root=args['root'], version='1.2.3', source='a'*40)
    assert chosen['hosts'][0]['host']['source'] != chosen['source']  # Separate producer code is explicit.
    original = {p.name: p.read_bytes() for p in args['dist'].iterdir()}
    result = handoff.assemble(**args)
    assert result['nativeDelivery']['kind'] == 'runtime-update'
    assert all((args['dist']/name).read_bytes() == body for name, body in original.items())
    assert len(handoff.verify_delivery(args['dist'], result, root=args['root'])) == 2
    assert not any('setup' in p.name for p in args['dist'].iterdir())
    assert result['nativeDelivery']['producers'][0]['inputs']['frozenSourcesSha256']


@pytest.mark.parametrize('fault', ['wheel', 'graph', 'worker', 'frozen', 'lock', 'notarized', 'first_chat', 'notary', 'original_run'])
def test_mismatched_native_inputs_never_reach_release_dist(prepared, fault):
    args, info, inputs, signeddir, hostdir, frozen = prepared
    if fault in {'wheel', 'graph', 'worker', 'frozen', 'lock'}:
        key = {'wheel':'appWheelSha256', 'graph':'hostGraphSha256', 'worker':'workerDeclarationSha256',
               'frozen':'frozenSourcesSha256', 'lock':'sharedRuntimeLockSha256'}[fault]
        inputs[key] = '0' * 64; write(hostdir / 'producer-inputs.json', inputs)
    elif fault == 'notary':
        write(signeddir / 'NOTARY-HOST.json', {'status': 'Rejected'})
    else:
        if fault == 'notarized': info['signing']['notarized'] = False
        if fault == 'first_chat': info['qualification']['firstChatNetworkBlocked'] = False
        if fault == 'original_run': info['original_inputs']['run_id'] = '99'
        write(signeddir / 'SIGNED-HOST-INFO.json', info)
    original = {p.name: p.read_bytes() for p in args['dist'].iterdir()}
    with pytest.raises(ValueError): handoff.assemble(**args)
    assert {p.name: p.read_bytes() for p in args['dist'].iterdir()} == original


def test_publisher_rechecks_original_notary_after_assembly(prepared):
    args, *_ = prepared
    result = handoff.assemble(**args)
    asset = next(row for row in result['nativeDelivery']['assets'] if row['kind'] == 'mac-host-notary')
    (args['dist'] / asset['name']).write_text('{}')
    with pytest.raises(ValueError, match='signing evidence changed'):
        handoff.verify_delivery(args['dist'], result, root=args['root'])


def test_signed_rebuild_keeps_source_graph_and_qualifies_its_actual_wheel_bytes(prepared):
    args, info, _, signed, unsigned, _ = prepared
    manifest_path = signed / 'archive' / info['manifest']['name']
    manifest = handoff.load(manifest_path)
    manifest['build_inputs']['wheels'][1]['sha256'] = 'd' * 64
    write(manifest_path, manifest)
    receipts = handoff.load(signed / 'inputs/wheel-receipts.json')
    receipts['work-only-tool']['sha256'] = 'd' * 64
    write(signed / 'inputs/wheel-receipts.json', receipts)
    reseal_signed_fixture(signed)
    signed_candidate = handoff.load(signed / 'candidate.json')
    original_candidate = handoff.load(unsigned / 'candidate.json')
    assert signed_candidate['manifestSha256'] != original_candidate['manifestSha256']
    result = handoff.assemble(**args)
    proof = result['nativeDelivery']['producers'][0]['graphQualification']
    assert proof['record'] == signed_candidate['qualification']
    assert proof['record'] != original_candidate['qualification']
    assert proof['files']['manifest.json'] == result['hosts'][0]['manifestSha256']
    retained = args['dist'] / handoff.NATIVE_QUALIFICATION_DIR / 'darwin-aarch64'
    assert handoff.load(retained / 'wheel-receipts.json') == receipts
    handoff.verify_delivery(args['dist'], result, root=args['root'])


@pytest.mark.parametrize('change', ['source', 'version'])
def test_independently_valid_signed_graph_cannot_change_original_source_selection(prepared, change):
    args, info, _, signed, _, _ = prepared
    manifest_path = signed / 'archive' / info['manifest']['name']
    candidate = handoff.load(signed / 'candidate.json')
    graph = candidate['qualification']['runtime']['componentGraph']
    lock = signed / 'inputs/uv.lock'
    if change == 'source':
        graph[1]['revision'] = 'e' * 40
        receipts = handoff.load(signed / 'inputs/wheel-receipts.json')
        receipts['work-only-tool']['revision'] = 'e' * 40
        receipts['work-only-tool']['acquisition']['git'] = receipts['work-only-tool']['acquisition']['git'].replace('b' * 40, 'e' * 40)
        write(signed / 'inputs/wheel-receipts.json', receipts)
        lock.write_text(lock.read_text().replace('b' * 40, 'e' * 40))
    else:
        graph[1]['version'] = '2.0'
        manifest = handoff.load(manifest_path)
        manifest['build_inputs']['wheels'][1]['version'] = '2.0'
        write(manifest_path, manifest)
        lock.write_text(lock.read_text().replace('version="1.0"', 'version="2.0"'))
    write(signed / 'candidate.json', candidate)
    reseal_signed_fixture(signed)
    # This producer is internally consistent; the original selection is still binding.
    handoff.qualify_native(signed, source='a' * 40, version='1.2.3', target='darwin-aarch64')
    with pytest.raises(ValueError, match='Signed native graph differs'):
        handoff.assemble(**args)


@pytest.mark.parametrize('change', ['probe', 'archive', 'lock', 'receipts', 'missing-candidate'])
def test_signed_producer_must_supply_its_own_valid_probe_and_inputs(prepared, change):
    args, _, _, signed, _, _ = prepared
    candidate_path = signed / 'candidate.json'
    candidate = handoff.load(candidate_path)
    if change == 'probe':
        candidate['qualification']['runtime']['probe']['workerImportsAvailable'] = False
        write(candidate_path, candidate)
    elif change == 'archive':
        candidate['sha256'] = '0' * 64
        write(candidate_path, candidate)
    elif change == 'missing-candidate':
        candidate_path.unlink()
    else:
        (signed / 'inputs' / ('uv.lock' if change == 'lock' else 'wheel-receipts.json')).write_text('changed')
    with pytest.raises((ValueError, FileNotFoundError)):
        handoff.assemble(**args)


def test_publisher_rejects_unsigned_probe_even_when_package_graph_matches(prepared):
    args, _, _, _, _, _ = prepared
    result = handoff.assemble(**args)
    folder = args['dist'] / handoff.NATIVE_QUALIFICATION_DIR / 'darwin-aarch64'
    manifest = handoff.load(folder / 'manifest.json')
    manifest['producer_note'] = 'different payload with the same dependency graph'
    write(folder / 'manifest.json', manifest)
    proof = result['nativeDelivery']['producers'][0]['graphQualification']
    proof['files']['manifest.json'] = handoff.sha(folder / 'manifest.json')
    proof['record']['manifestSha256'] = handoff.sha(folder / 'manifest.json')
    with pytest.raises(ValueError, match='Delivered payload differs'):
        handoff.verify_delivery(args['dist'], result, root=args['root'])
