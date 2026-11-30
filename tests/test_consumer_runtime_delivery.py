"""Original signed runtime provenance, without claiming real native signing."""
import importlib.util
import json
from pathlib import Path
import shutil

import pytest

from test_consumer_release_assets import candidate

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('runtime_delivery', ROOT / 'scripts/consumer_release_handoff.py')
handoff = importlib.util.module_from_spec(spec); spec.loader.exec_module(handoff)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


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
    _, native = input_fixture(hostdir, manifest)
    write(hostdir / 'candidate.json', {'source': source, 'version': '1.2.3', 'target': target,
                                     'manifestSha256': native['manifestSha256'], 'qualification': native})
    qualification = application_qualification(root, evidence, source, '1.2.3', monkeypatch)
    signeddir = tmp_path / 'signed'; (signeddir / 'archive').mkdir(parents=True)
    shutil.copyfile(archive, signeddir / 'archive' / archive.name)
    manifest_name = archive.name.removesuffix('.zip') + '.manifest.json'
    shutil.copyfile(tmp_path / 'payload/bundle.json', signeddir / 'archive' / manifest_name)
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
