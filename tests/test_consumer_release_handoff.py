import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import plistlib
import shutil
import stat
import zipfile

import pytest
import yaml

ROOT = Path(__file__).parents[1]
spec = importlib.util.spec_from_file_location('consumer_release_handoff_test', ROOT / 'scripts/consumer_release_handoff.py')
handoff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(handoff)
SOURCE = 'a' * 40
VERSION = '1.2.3'


def policy(root, targets=()):
    root.mkdir(exist_ok=True)
    text = '[project]\nversion = "1.2.3"\n'
    if targets:
        text += '\n[tool.amplifier.release]\nnative_delivery = true\nnative_targets = ' + json.dumps(list(targets)) + '\n'
    (root / 'pyproject.toml').write_text(text)
    return root


def selected(target='linux-x86_64'):
    return {'schemaVersion': 1, 'version': VERSION, 'source': SOURCE,
            'application': {'runId': '100', 'source': SOURCE},
            'hosts': [{'target': target, 'host': {'runId': '101', 'source': SOURCE}}]}


def run(chosen=None):
    chosen = chosen or selected()['application']
    return {'id': int(chosen['runId']), 'head_sha': chosen['source'], 'run_attempt': 1,
            'repository': {'full_name': handoff.UNIFIED}, 'head_repository': {'full_name': handoff.UNIFIED},
            'path': '.github/workflows/consumer-host-candidates.yml', 'status': 'completed', 'conclusion': 'success'}


class Github:
    def __init__(self, originals):
        self.originals, self.reads = originals, []

    def artifact(self, repository, chosen, *, workflows, name, destination):
        self.reads.append((repository, chosen, workflows, name))
        shutil.copytree(self.originals[name], destination)
        return {'repository': repository, 'source': chosen['source'], 'runId': chosen['runId'],
                'attempt': chosen.get('attempt', 1), 'workflow': '.github/workflows/' + workflows[0],
                'artifact': name, 'artifactId': 123, 'transportSha256': 'f' * 64}


def application(tmp_path):
    original = tmp_path / 'original-application'; original.mkdir()
    wheel = original / f'amplifier_unified-{VERSION}-py3-none-any.whl'; wheel.write_bytes(b'original qualified wheel')
    sdist = original / f'amplifier_unified-{VERSION}.tar.gz'; sdist.write_bytes(b'original source distribution')
    (original / 'SHA256SUMS').write_text(''.join(f'{handoff.sha(path)}  {path.name}\n' for path in (wheel, sdist)))
    github = Github({'release-distributions': original})
    work = tmp_path / 'app-work'; work.mkdir()
    dist = tmp_path / 'dist'
    proof = handoff.application(selected(), dist=dist, work=work, github=github)
    return dist, proof, github


def host(tmp_path, dist, target='linux-x86_64'):
    folder = tmp_path / target; folder.mkdir()
    payload = folder / 'payload'; payload.mkdir()
    interpreter = 'python/python.exe' if target.startswith('windows-') else 'python/bin/python3.13'
    python = payload / interpreter; python.parent.mkdir(parents=True)
    python.write_bytes(b'not executed'); python.chmod(0o755)
    manifest = {'schema_version': 1, 'product': 'amplifier-unified', 'version': VERSION,
                'source': SOURCE, 'target': target, 'python': interpreter,
                'build_inputs': {'wheels': [{'name': 'amplifier-unified', 'version': VERSION,
                    'sha256': handoff.sha(dist / f'amplifier_unified-{VERSION}-py3-none-any.whl')}]},
                'files': [{'path': interpreter, 'sha256': handoff.sha(python),
                           'size': python.stat().st_size, 'mode': 0o755}]}
    (payload / 'bundle.json').write_text(json.dumps(manifest))
    archives = folder / 'archive'; archives.mkdir()
    archive = archives / f'amplifier-unified-{VERSION}-{target}.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        for path in payload.rglob('*'):
            if path.is_file():
                zipped.write(path, path.relative_to(payload).as_posix())
    row = {'target': target, 'revision': SOURCE, 'version': VERSION, 'sha256': handoff.sha(archive),
           'manifestSha256': handoff.sha(payload / 'bundle.json'), 'archive': '/do/not/use/build/machine/path.zip'}
    (folder / 'candidate.json').write_text(json.dumps(row))
    if target.startswith('linux-'):
        setup = folder / 'linux-setup'; setup.mkdir()
        installer = setup / f'amplifier-unified-{VERSION}-{target}.run'; installer.write_bytes(b'original installer')
        receipt = {'kind': 'linux-user-installer', 'version': VERSION, 'revision': SOURCE, 'target': target,
                   'hostArchiveUnchanged': True, 'installer': installer.name, 'sha256': handoff.sha(installer),
                   'delivery': {'sha256': row['sha256'], 'manifestSha256': row['manifestSha256']}}
        (setup / 'linux-installer.json').write_text(json.dumps(receipt))
    return folder, row


def test_legacy_is_unchanged_but_declared_delivery_cannot_fall_back(tmp_path):
    root = policy(tmp_path / 'source')
    assert handoff.selection('', root=root, version=VERSION, source=SOURCE) is None
    policy(root, ['linux-x86_64', 'darwin-aarch64'])
    with pytest.raises(ValueError, match='Finish its native producers'):
        handoff.selection('', root=root, version=VERSION, source=SOURCE)
    with pytest.raises(ValueError, match='missing required'):
        handoff.selection(json.dumps(selected()), root=root, version=VERSION, source=SOURCE)
    with pytest.raises(ValueError, match='select successful original producers'):
        handoff.require_delivery(root, tmp_path)


def test_windows_arm_archive_is_not_a_complete_native_delivery(tmp_path):
    from amplifier_web.consumer_bundles import TARGETS
    assert 'windows-aarch64' in TARGETS
    root = policy(tmp_path / 'source', ['windows-aarch64'])
    with pytest.raises(ValueError, match='required native release targets'):
        handoff.required_targets(root)
    policy(root)
    with pytest.raises(ValueError, match='supported and unique'):
        handoff.selection(json.dumps(selected('windows-aarch64')), root=root, version=VERSION, source=SOURCE)
    with pytest.raises(ValueError, match='supported complete installer'):
        handoff.verify_delivery(tmp_path, {'hosts': [{'target': 'windows-aarch64'}]}, root=root)


@pytest.mark.parametrize('change', ['source', 'version', 'duplicate', 'run', 'attempt', 'mac-signing'])
def test_selection_refuses_ambiguous_or_incomplete_producers(tmp_path, change):
    value = selected(); root = policy(tmp_path / 'source')
    if change == 'source': value['source'] = 'b' * 40
    elif change == 'version': value['version'] = '1.2.4'
    elif change == 'duplicate': value['hosts'].append(copy.deepcopy(value['hosts'][0]))
    elif change == 'run': value['application']['runId'] = 'latest'
    elif change == 'attempt': value['application']['attempt'] = 0
    else: value['hosts'][0]['target'] = 'darwin-aarch64'
    with pytest.raises(ValueError):
        handoff.selection(json.dumps(value), root=root, version=VERSION, source=SOURCE)


@pytest.mark.parametrize('change', ['repository', 'fork', 'workflow', 'source', 'run', 'attempt', 'status', 'failure'])
def test_run_identity_requires_successful_original_allowlisted_workflow(change):
    value = run(); chosen = selected()['application']
    handoff.validate_run(value, chosen, repository=handoff.UNIFIED, workflows=['consumer-host-candidates.yml'])
    if change == 'repository': value['repository']['full_name'] = 'elsewhere/repo'
    elif change == 'fork': value['head_repository']['full_name'] = 'elsewhere/repo'
    elif change == 'workflow': value['path'] = '.github/workflows/other.yml'
    elif change == 'source': value['head_sha'] = 'b' * 40
    elif change == 'run': value['id'] = 200
    elif change == 'attempt': value['run_attempt'] = 2
    elif change == 'status': value['status'] = 'in_progress'
    else: value['conclusion'] = 'failure'
    with pytest.raises(ValueError, match='has not succeeded'):
        handoff.validate_run(value, chosen, repository=handoff.UNIFIED, workflows=['consumer-host-candidates.yml'])


@pytest.mark.parametrize('name,mode', [('../outside', 0), ('/absolute', 0), ('folder\\other', 0), ('link', stat.S_IFLNK | 0o777)])
def test_transport_zip_cannot_escape_or_follow_links(tmp_path, name, mode):
    archive = tmp_path / 'artifact.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        info = zipfile.ZipInfo(name); info.external_attr = mode << 16
        zipped.writestr(info, b'bad')
    with pytest.raises(ValueError, match='Unsafe'):
        handoff.extract_artifact(archive, tmp_path / 'extracted')
    assert not (tmp_path / 'outside').exists()


@pytest.mark.parametrize('change', ['none', 'expired', 'ambiguous', 'digest'])
def test_github_download_is_bound_to_one_original_artifact(tmp_path, monkeypatch, change):
    archive = tmp_path / 'input.zip'
    with zipfile.ZipFile(archive, 'w') as zipped:
        zipped.writestr('original.txt', b'original')
    item = {'id': 42, 'name': 'release-distributions', 'expired': False,
            'size_in_bytes': archive.stat().st_size, 'digest': 'sha256:' + handoff.sha(archive)}
    if change == 'expired': item['expired'] = True
    if change == 'digest': item['digest'] = 'sha256:' + 'e' * 64
    items = [item, item.copy()] if change == 'ambiguous' else [item]
    github = handoff.Github()
    monkeypatch.setattr(github, 'json', lambda endpoint: {'total_count': len(items), 'artifacts': items}
                        if '/artifacts?' in endpoint else run())
    downloaded = []

    def download(args, *, stdout, check):
        downloaded.append(args)
        assert args == ['gh', 'api', f'repos/{handoff.UNIFIED}/actions/artifacts/42/zip']
        stdout.write(archive.read_bytes())

    monkeypatch.setattr(handoff.subprocess, 'run', download)
    arguments = dict(workflows=['consumer-host-candidates.yml'], name='release-distributions', destination=tmp_path / 'download')
    if change == 'none':
        proof = github.artifact(handoff.UNIFIED, selected()['application'], **arguments)
        assert proof['artifactId'] == 42 and proof['transportSha256'] == handoff.sha(archive)
        assert (tmp_path / 'download/original.txt').read_bytes() == b'original'
    else:
        with pytest.raises(ValueError):
            github.artifact(handoff.UNIFIED, selected()['application'], **arguments)
        if change in {'expired', 'ambiguous'}:
            assert not downloaded


def test_original_application_and_complete_linux_installer_are_reused(tmp_path):
    dist, proof, github = application(tmp_path)
    root = policy(tmp_path / 'source', ['linux-x86_64'])
    folder, row = host(tmp_path, dist)
    github.originals['consumer-host-linux-x86_64'] = folder
    before = {p.name: p.read_bytes() for p in dist.iterdir()}
    work = tmp_path / 'native-work'; work.mkdir()
    value = handoff.selection(json.dumps(selected()), root=root, version=VERSION, source=SOURCE)
    receipt = handoff.assemble(value, root=root, dist=dist, work=work, github=github, application_proof=proof)
    assert {name: (dist / name).read_bytes() for name in before} == before
    assert handoff.sha(dist / f'amplifier-unified-{VERSION}-linux-x86_64.zip') == row['sha256']
    assert len(handoff.verify_delivery(dist, receipt, root=root)) == 2
    assert receipt['nativeDelivery']['application'] == proof
    assert (dist / f'amplifier-unified-{VERSION}-linux-x86_64.run').read_bytes() == b'original installer'
    handoff.require_delivery(root, dist)
    receipt['nativeDelivery']['assets'] = []
    with pytest.raises(ValueError, match='original installer'):
        handoff.verify_delivery(dist, receipt, root=root)


@pytest.mark.parametrize('mutation', ['extra', 'retarget', 'kind', 'duplicate'])
def test_final_delivery_rejects_noncanonical_or_reassigned_extra_assets(tmp_path, mutation):
    dist, proof, github = application(tmp_path)
    root = policy(tmp_path / 'source', ['linux-x86_64'])
    folder, _ = host(tmp_path, dist)
    github.originals['consumer-host-linux-x86_64'] = folder
    work = tmp_path / 'native-work'; work.mkdir()
    receipt = handoff.assemble(selected(), root=root, dist=dist, work=work, github=github, application_proof=proof)
    assets = receipt['nativeDelivery']['assets']
    if mutation == 'extra':
        unrelated = dist / 'unrelated.exe'; unrelated.write_bytes(b'not a selected installer')
        assets.append({'name': unrelated.name, 'sha256': handoff.sha(unrelated),
                       'target': 'linux-x86_64', 'kind': 'linux-setup'})
    elif mutation == 'retarget':
        assets[0]['target'] = 'linux-aarch64'
    elif mutation == 'kind':
        assets[0]['kind'] = 'mac-setup'
    else:
        assets.append(copy.deepcopy(assets[0]))
    with pytest.raises(ValueError, match='changed after handoff'):
        handoff.verify_delivery(dist, receipt, root=root)


def test_packaged_windows_uses_the_existing_qualification_owner(tmp_path, monkeypatch):
    import release_qualification
    graph = [{'name': 'fixture-component', 'url': 'https://github.com/microsoft/fixture', 'revision': 'd' * 40}]
    report = tmp_path / 'windows-consumer-release.json'
    report.write_text(json.dumps({'kind': 'windows-consumer-packaged', 'qualification': {'componentGraph': graph}}))
    calls = []

    def compare(root, evidence, candidate, plan, receipts):
        calls.append((root, evidence, candidate, json.loads(plan.read_text()), receipts))
        raise ValueError('Original Windows graph differs from current runtime qualification')

    monkeypatch.setattr(release_qualification, 'verify_consumer', compare)
    selected = {'evidence': tmp_path / 'host-resolution', 'candidate': 'qualified-candidate', 'receipts': tmp_path / 'receipts'}
    with pytest.raises(ValueError, match='differs from current runtime'):
        handoff.qualify_windows(report, root=tmp_path, work=tmp_path, qualification=selected)
    assert calls == [(tmp_path, selected['evidence'], selected['candidate'], {'graph': graph}, selected['receipts'])]
    assert handoff.load(report)['qualification']['componentGraph'] == graph
    with pytest.raises(ValueError, match='host/runtime qualification'):
        handoff.qualify_windows(report, root=tmp_path, work=tmp_path, qualification=None)


def windows(tmp_path, dist, scripts):
    import windows_consumer_release as native
    from test_windows_consumer_scan import compiler_fixture, clean_scan
    from amplifier_web.app_component_graph import digest
    folder, row = host(tmp_path, dist, 'windows-x86_64')
    setup = folder / 'windows-setup'; setup.mkdir()
    command = setup / 'amplifier-unified.exe'; command.write_bytes(b'MZ fixture command, never executed')
    source = native.stage_command_source(scripts, setup)
    plan = {'schema': 2, 'kind': 'windows-consumer-packaged', 'source': SOURCE, 'version': VERSION,
            'delivery': {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{VERSION}/amplifier-unified-{VERSION}-windows-x86_64.zip',
                         'sha256': row['sha256'], 'manifestSha256': row['manifestSha256'], 'target': row['target']},
            'bytes': (folder / 'archive' / f'amplifier-unified-{VERSION}-windows-x86_64.zip').stat().st_size}
    (setup / native.PLAN).write_bytes(native.consumer_plan(plan))
    executable = setup / native.names(VERSION); executable.write_bytes(b'MZ fixture setup, never executed')
    (setup / native.STABLE).write_bytes(executable.read_bytes())
    graph = [{'name': 'amplifier-unified', 'version': VERSION, 'url': 'https://github.com/' + handoff.UNIFIED, 'revision': SOURCE}]
    flags = ['ok', 'isolated', 'packageInEnvironment', 'frontendPresent', 'loginAvailable', 'workerImportsAvailable']
    inputs = native.sources(scripts, consumer=plan, command=command.read_bytes())
    report = {'schema': 2, 'kind': plan['kind'], 'source': SOURCE, 'version': VERSION,
              'archiveSha256': row['sha256'], 'manifestSha256': row['manifestSha256'],
              'planSha256': handoff.sha(setup / native.PLAN), 'commandSourceSha256': handoff.sha(source),
              'commandSha256': handoff.sha(command), 'compiler': compiler_fixture(),
              'qualification': {'probe': {**dict.fromkeys(flags, True), 'version': VERSION, 'stage': 'complete'},
                                'componentGraph': graph, 'componentDigest': digest(graph), 'extras': []},
              'exe': {'name': executable.name, 'bytes': executable.stat().st_size, 'sha256': handoff.sha(executable)},
              'buildInputs': {name: {'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()} for name, raw in inputs.items()},
              'installedPayloadVerified': True, 'signed': False, 'publicAcceptance': False}
    (setup / native.REPORT).write_text(json.dumps(report))
    paths = [executable, setup / native.STABLE, setup / native.PLAN, setup / native.REPORT]
    (setup / native.SUMS).write_text(''.join(f'{handoff.sha(path)}  {path.name}\n' for path in paths))
    clean_scan(setup, folder / 'archive' / f'amplifier-unified-{VERSION}-windows-x86_64.zip')
    return folder, row


@pytest.mark.parametrize('newline', [b'\n', b'\r\n'])
@pytest.mark.parametrize('failure', ['changed-input', 'missing-input', 'promotion',
                                    'changed-scan', 'missing-scan', 'detected-scan', 'scan-promotion'])
def test_windows_handoff_retains_canonical_compiler_input_for_final_publisher(tmp_path, monkeypatch, newline, failure):
    import release_qualification
    import windows_consumer_release as native
    from scan_windows_consumer import REPORT as SCAN_REPORT
    from consumer_release_assets import verify
    scripts = tmp_path / 'producer-scripts'; scripts.mkdir()
    for name in ['install.ps1', 'windows_bootstrap_native.cs', 'windows_bootstrap_capsule.py',
                 'windows_private_git.py', 'windows_consumer_command.cs']:
        canonical = (ROOT / 'scripts' / name).read_text(encoding='utf-8').encode('utf-8')
        (scripts / name).write_bytes(canonical.replace(b'\n', newline))
    dist, proof, github = application(tmp_path)
    folder, row = windows(tmp_path, dist, scripts)
    github.originals['consumer-host-windows-x86_64'] = folder
    originals = {p.relative_to(folder).as_posix(): handoff.sha(p) for p in folder.rglob('*') if p.is_file()}
    # Producer inputs model either Windows CRLF or POSIX LF. The real verifier
    # runs from this Linux checkout and must retain the exact compiled input.
    monkeypatch.setattr(release_qualification, 'verify_consumer', lambda *args: None)
    work = tmp_path / 'native-work'; work.mkdir()
    root = policy(tmp_path / 'source', ['windows-x86_64'])
    def assemble():
        return handoff.assemble(selected('windows-x86_64'), root=root, dist=dist, work=work, github=github,
                                application_proof=proof, qualification={'evidence': tmp_path, 'candidate': 'fixture', 'receipts': tmp_path})
    if failure in {'promotion', 'scan-promotion'}:
        original_files = {path.name: path.read_bytes() for path in dist.iterdir()}
        copy = shutil.copyfileobj
        def fail_private_promotion(incoming, outgoing, *args):
            selected = SCAN_REPORT if failure == 'scan-promotion' else native.COMMAND_SOURCE
            if Path(outgoing.name) == dist / selected:
                raise OSError('fixture failure preserving private input')
            return copy(incoming, outgoing, *args)
        monkeypatch.setattr(shutil, 'copyfileobj', fail_private_promotion)
        with pytest.raises(OSError, match='private input'):
            assemble()
        assert {path.name: path.read_bytes() for path in dist.iterdir()} == original_files
        return
    assemble()
    assert (dist / native.COMMAND_SOURCE).read_bytes() == (folder / 'windows-setup' / native.COMMAND_SOURCE).read_bytes()
    assert b'\r\n' not in (dist / native.COMMAND_SOURCE).read_bytes()
    assert (dist / SCAN_REPORT).read_bytes() == (folder / 'windows-setup' / SCAN_REPORT).read_bytes()
    assert {p.relative_to(folder).as_posix(): handoff.sha(p) for p in folder.rglob('*') if p.is_file()} == originals
    spec = importlib.util.spec_from_file_location('windows_handoff_publisher', ROOT / 'scripts/release.py')
    publisher = importlib.util.module_from_spec(spec); spec.loader.exec_module(publisher)
    published = publisher.consumer_assets(ROOT, dist, VERSION, SOURCE)
    published += verify(dist, version=VERSION, revision=SOURCE)
    assert dist / native.COMMAND_SOURCE not in published
    assert dist / SCAN_REPORT not in published
    assert dist / 'amplifier-unified.exe' not in published
    if failure == 'changed-input':
        (dist / native.COMMAND_SOURCE).write_bytes(b'changed compiler input')
    elif failure == 'missing-input':
        (dist / native.COMMAND_SOURCE).unlink()
    elif failure == 'missing-scan':
        (dist / SCAN_REPORT).unlink()
    else:
        scan = json.loads((dist / SCAN_REPORT).read_text())
        if failure == 'detected-scan':
            scan['status'] = 'not-clean'
        else:
            scan['assets'][0]['sha256'] = 'f' * 64
        (dist / SCAN_REPORT).write_text(json.dumps(scan))
    with pytest.raises(ValueError, match='Release command failed'):
        publisher.consumer_assets(ROOT, dist, VERSION, SOURCE)


@pytest.mark.parametrize('change', ['application', 'candidate', 'installer', 'archive'])
def test_failed_native_handoff_preserves_qualified_application_bytes(tmp_path, change):
    dist, proof, github = application(tmp_path); root = policy(tmp_path / 'source')
    folder, row = host(tmp_path, dist); github.originals['consumer-host-linux-x86_64'] = folder
    if change == 'application': proof['source'] = 'b' * 40
    elif change == 'candidate':
        row['revision'] = 'b' * 40; (folder / 'candidate.json').write_text(json.dumps(row))
    elif change == 'installer': (folder / 'linux-setup' / f'amplifier-unified-{VERSION}-linux-x86_64.run').write_bytes(b'changed')
    else: (folder / 'archive' / f'amplifier-unified-{VERSION}-linux-x86_64.zip').write_bytes(b'changed')
    before = {p.name: p.read_bytes() for p in dist.iterdir()}
    work = tmp_path / 'native-work'; work.mkdir()
    with pytest.raises((ValueError, zipfile.BadZipFile)):
        handoff.assemble(selected(), root=root, dist=dist, work=work, github=github, application_proof=proof)
    assert {p.name: p.read_bytes() for p in dist.iterdir()} == before


def mac(tmp_path):
    folder = tmp_path / 'setup'; folder.mkdir()
    signed = tmp_path / 'signed'; signed.mkdir()
    host_zip, manifest = b'original signed host', b'original manifest'
    import hashlib
    host = {'target': 'darwin-aarch64', 'version': VERSION, 'source': SOURCE,
            'sha256': hashlib.sha256(host_zip).hexdigest(), 'manifestSha256': hashlib.sha256(manifest).hexdigest()}
    producer = {'source': 'b' * 40, 'runId': '200'}
    signed_producer = {'source': 'c' * 40, 'runId': '201'}
    (signed / 'SIGNED-HOST-INFO.json').write_text(json.dumps({'signing': {'notary_request_id': 'host-request'}}))
    (signed / 'NOTARY-HOST.json').write_text(json.dumps({'status': 'Accepted', 'archiveUnchanged': True,
        'request_id': 'host-request', 'archive_sha256': host['sha256']}))
    base = f'amplifier-unified-setup-{VERSION}-darwin-aarch64'
    receipt = {'schema_version': 1, 'product': 'amplifier-host-installer', 'target': host['target'],
               'host': {'target': host['target'], 'source': SOURCE, 'version': VERSION,
                        'archive_sha256': host['sha256'], 'manifest_sha256': host['manifestSha256']},
               'native': {'repository': handoff.MAC, 'source': producer['source'], 'version': '2.0.0', 'build': '42',
                          'bundleIdentifier': 'com.microsoft.amplifier.host-setup'},
               'producer': {'repository': handoff.MAC, 'revision': producer['source'], 'run_id': producer['runId']},
               'hostRun': signed_producer['runId'], 'hostReceiptSha256': handoff.sha(signed / 'SIGNED-HOST-INFO.json'),
               'signing': {'kind': 'DeveloperID', 'notarized': True, 'diskImageNotarized': True}}
    with zipfile.ZipFile(folder / (base + '.zip'), 'w') as zipped:
        prefix = 'Amplifier Host Setup.app/Contents/'
        zipped.writestr(prefix + 'Info.plist', plistlib.dumps({'CFBundleIdentifier': 'com.microsoft.amplifier.host-setup',
            'CFBundleExecutable': 'AmplifierHostSetup', 'CFBundleShortVersionString': '2.0.0', 'CFBundleVersion': '42'}))
        zipped.writestr(prefix + 'Resources/Host/host.zip', host_zip)
        zipped.writestr(prefix + 'Resources/Host/host.manifest.json', manifest)
    (folder / (base + '.dmg')).write_bytes(b'final signed and stapled disk image')
    receipt['assets'] = {base + suffix: handoff.sha(folder / (base + suffix)) for suffix in ('.zip', '.dmg')}
    (folder / 'HOST-SETUP-CANDIDATE.json').write_text(json.dumps(receipt))
    (folder / 'notary').mkdir()
    for index, name in enumerate(receipt['assets']):
        (folder / 'notary' / f'{index}.json').write_text(json.dumps({'archive_name': name, 'status': 'Accepted',
            'exit_code': 0, 'archive_sha256': 'e' * 64, 'request_id': f'setup-{index}'}))
    return folder, signed, host, producer, signed_producer, receipt


def test_signed_mac_originals_and_pre_staple_notary_receipts_are_preserved(tmp_path):
    folder, signed, host, producer, signed_producer, receipt = mac(tmp_path)
    dist = tmp_path / 'dist'; dist.mkdir(); assets = []
    handoff.mac_assets(folder, signed, host, producer, signed_producer, dist, assets)
    assert len(assets) == 7
    for name, digest in receipt['assets'].items():
        assert handoff.sha(dist / name) == digest
        assert handoff.load(dist / (name + '.notary.json'))['archive_sha256'] == 'e' * 64


@pytest.mark.parametrize('change', ['unsigned', 'notary', 'host', 'producer', 'receipt', 'container', 'inner'])
def test_mac_refuses_missing_signing_and_substituted_originals(tmp_path, change):
    folder, signed, host, producer, signed_producer, receipt = mac(tmp_path)
    if change == 'unsigned': receipt['signing']['kind'] = 'adhoc'
    elif change == 'notary': receipt['signing']['diskImageNotarized'] = False
    elif change == 'host': receipt['hostRun'] = '300'
    elif change == 'producer': receipt['native']['source'] = 'd' * 40
    elif change == 'receipt': receipt['hostReceiptSha256'] = 'd' * 64
    elif change == 'container': next(folder.glob('*.dmg')).write_bytes(b'substitution')
    else:
        receipt['host']['archive_sha256'] = host['sha256'] = 'e' * 64
    (folder / 'HOST-SETUP-CANDIDATE.json').write_text(json.dumps(receipt))
    dist = tmp_path / 'dist'; dist.mkdir()
    with pytest.raises(ValueError):
        handoff.mac_assets(folder, signed, host, producer, signed_producer, dist, [])


def test_workflow_reuses_originals_and_cannot_publish_an_implicit_legacy_fallback():
    workflow = yaml.load((ROOT / '.github/workflows/release.yml').read_text(), Loader=yaml.BaseLoader)
    jobs = workflow['jobs']; prepare = jobs['prepare']['steps']; release = jobs['release']['steps']
    assert 'consumer_selection' in workflow['on']['workflow_dispatch']['inputs']
    original = next(step for step in prepare if step.get('id') == 'native-inputs')
    assert 'consumer_release_handoff.py application' in original['run']
    build = next(step for step in prepare if step.get('name') == 'Build and verify distributions')
    assert 'if [ "$NATIVE_DELIVERY" != true ]; then' in build['run']
    assert build['env']['NATIVE_DELIVERY'] == '${{ steps.native-inputs.outputs.enabled }}'
    assert jobs['windows-consumer']['if'] == "needs.prepare.outputs.windows_complete != 'true'"
    assert "needs.prepare.result == 'success'" in jobs['release']['if']
    assert "needs.windows-consumer.result == 'skipped'" in jobs['release']['if']
    checked = next(i for i, step in enumerate(release) if 'verify-receipts' in step.get('run', ''))
    native = next(i for i, step in enumerate(release) if 'consumer_release_handoff.py assets' in step.get('run', ''))
    publish = next(i for i, step in enumerate(release) if 'publish --tag' in step.get('run', ''))
    assert checked < native < publish
    assert release[publish]['env']['GH_TOKEN'] == '${{ github.token }}'


def test_canonical_publish_refuses_missing_native_delivery_before_external_effects(tmp_path, monkeypatch):
    root = policy(tmp_path / 'source', ['linux-x86_64'])
    (root / 'scripts').mkdir()
    shutil.copyfile(ROOT / 'scripts/consumer_release_handoff.py', root / 'scripts/consumer_release_handoff.py')
    specification = importlib.util.spec_from_file_location('release_handoff_guard_test', ROOT / 'scripts/release.py')
    release = importlib.util.module_from_spec(specification); specification.loader.exec_module(release)
    monkeypatch.setattr(release, 'version_at', lambda _: VERSION)
    calls = []

    def command(*args, **kwargs):
        calls.append(args)
        assert args == ('git', 'rev-parse', 'HEAD')
        return SOURCE

    monkeypatch.setattr(release, 'run', command)
    with pytest.raises(ValueError, match='select successful original producers'):
        release.publish(root, handoff.UNIFIED, 'v' + VERSION, SOURCE, tmp_path / 'dist')
    assert calls == [('git', 'rev-parse', 'HEAD')]
