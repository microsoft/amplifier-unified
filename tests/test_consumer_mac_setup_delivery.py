"""Original Mac Setup delivery through the canonical native release handoff."""
import json
import plistlib
import shutil
import zipfile

import pytest

from test_consumer_runtime_delivery import handoff, prepared, write


def bind_assets(folder, metadata):
    metadata['assets'] = {name: handoff.sha(folder / name) for name in metadata['assets']}
    write(folder / 'HOST-SETUP-CANDIDATE.json', metadata)


@pytest.fixture
def setup(prepared):
    args, _, _, signed, _, _ = prepared
    version, target, source = '1.2.3', 'darwin-aarch64', 'a' * 40
    chosen = {'runId': '44', 'source': 'd' * 40, 'attempt': 2, 'composerSource': 'e' * 40}
    args['value']['hosts'][0]['setup'] = chosen
    folder = signed.parent / 'setup'; folder.mkdir()
    names = handoff.mac_setup_names(version, target)
    host_candidate = handoff.load(signed / 'candidate.json')
    host = {'source': source, 'version': version, 'target': target,
            'asset_name': f'amplifier-unified-{version}-{target}.zip',
            'archive_sha256': host_candidate['sha256'], 'manifest_sha256': host_candidate['manifestSha256']}
    metadata = {'schema_version': 1, 'product': 'amplifier-host-installer', 'target': target,
        'host': host, 'recoveryOnly': False, 'composerSource': chosen['composerSource'],
        'native': {'repository': handoff.MAC, 'source': chosen['source'], 'version': '2.3.4', 'build': '11',
                   'bundleIdentifier': 'com.microsoft.amplifier.host-setup'}}
    prefix = 'Amplifier Host Setup.app/Contents/'
    with zipfile.ZipFile(folder / names['archive'], 'w') as archive:
        archive.writestr(prefix + 'Info.plist', plistlib.dumps({
            'CFBundleIdentifier': metadata['native']['bundleIdentifier'], 'CFBundleExecutable': 'AmplifierHostSetup',
            'CFBundleShortVersionString': '2.3.4', 'CFBundleVersion': '11'}))
        archive.writestr(prefix + 'Resources/BUILD-INFO.json', json.dumps(metadata))
        archive.writestr(prefix + 'Resources/Host/delivery.json', json.dumps({'schema_version': 1, **host}))
        archive.write(signed / 'archive' / host['asset_name'], prefix + 'Resources/Host/host.zip')
        archive.write(signed / 'archive' / host['asset_name'].replace('.zip', '.manifest.json'),
                      prefix + 'Resources/Host/host.manifest.json')
    (folder / names['diskImage']).write_bytes(b'synthetic disk image; never mounted')
    metadata.update(assets={names[key]: '' for key in ('archive', 'diskImage')},
        producer={'repository': handoff.MAC, 'revision': chosen['source'], 'run_id': chosen['runId']},
        hostRun='33', hostReceiptSha256=handoff.sha(signed / 'SIGNED-HOST-INFO.json'),
        signing={'kind': 'DeveloperID', 'notarized': True, 'diskImageNotarized': True},
        qualificationOnly=True, publicRelease=False, nativeInstallerInteractionTested=False)
    bind_assets(folder, metadata)
    for key in ('archive', 'diskImage'):
        # Apple receives pre-stapling bytes; these intentionally differ from final assets.
        write(folder / 'notary' / (names[key] + '.submission.json'), {
            'schema_version': 1, 'archive_name': names[key], 'archive_sha256': 'f' * 64,
            'request_id': key + '-accepted-request', 'status': 'Accepted', 'exit_code': 0, 'result_sha256': 'e' * 64})
    original = args['github']

    class Artifacts:
        workflow = 'host-setup-candidate.yml'

        def artifact(self, repository, selected, *, workflows, name, destination):
            if name != 'amplifier-unified-host-setup-' + target:
                return original.artifact(repository, selected, workflows=workflows, name=name, destination=destination)
            assert repository == handoff.MAC and selected == chosen
            assert set(workflows) == set(handoff.MAC_SETUP_WORKFLOWS)
            shutil.copytree(folder, destination)
            return {**selected, 'repository': repository, 'artifact': name,
                    'workflow': '.github/workflows/' + self.workflow, 'artifactId': 444, 'transportSha256': 'f' * 64}

    args['github'] = Artifacts()
    return args, folder, metadata


@pytest.mark.parametrize('workflow', handoff.MAC_SETUP_WORKFLOWS)
def test_canonical_platform_delivery_includes_original_setup_without_claiming_gui_acceptance(setup, workflow):
    args, folder, metadata = setup
    args['github'].workflow = workflow
    assert handoff.selection(json.dumps(args['value']), root=args['root'], version='1.2.3', source='a' * 40) == args['value']
    original_app = {p.name: p.read_bytes() for p in args['dist'].iterdir()}
    result = handoff.assemble(**args)
    names = handoff.mac_setup_names('1.2.3', 'darwin-aarch64')
    assert all((args['dist'] / name).read_bytes() == body for name, body in original_app.items())
    for name in metadata['assets']:
        assert (args['dist'] / name).read_bytes() == (folder / name).read_bytes()
    assert (args['dist'] / names['receipt']).read_bytes() == (folder / 'HOST-SETUP-CANDIDATE.json').read_bytes()
    proof = result['nativeDelivery']['producers'][0]
    assert proof['setup']['attempt'] == 2 and proof['setup']['workflow'].endswith(workflow)
    assert proof['setupQualification'] == {'nativeInstallerInteractionTested': False}
    public = handoff.verify_delivery(args['dist'], result, root=args['root'])
    assert set(names.values()).issubset({path.name for path in public})
    import platform_release
    paths = platform_release.platform_assets(args['root'], args['dist'], public, '1.2.3', 'a' * 40)
    delivery = handoff.load(next(path for path in paths if path.name.endswith('.delivery.json')))
    assert set(names.values()).issubset({asset['name'] for asset in delivery['nativeDelivery']['assets']})


@pytest.mark.parametrize('fault', ['native', 'composer', 'host-source', 'host-run', 'host-receipt',
    'producer-run', 'recovery', 'signing', 'zip', 'dmg', 'notary', 'missing-notary', 'gui-scope'])
def test_mismatched_setup_never_changes_release_distributions(setup, fault):
    args, folder, metadata = setup
    names = handoff.mac_setup_names('1.2.3', 'darwin-aarch64')
    if fault == 'native': metadata['native']['source'] = 'f' * 40
    elif fault == 'composer': metadata['composerSource'] = 'f' * 40
    elif fault == 'host-source': metadata['host']['source'] = 'f' * 40
    elif fault == 'host-run': metadata['hostRun'] = '99'
    elif fault == 'host-receipt': metadata['hostReceiptSha256'] = 'f' * 64
    elif fault == 'producer-run': metadata['producer']['run_id'] = '99'
    elif fault == 'recovery': metadata['recoveryOnly'] = True
    elif fault == 'signing': metadata['signing']['diskImageNotarized'] = False
    elif fault in ('zip', 'dmg'):
        (folder / names['archive' if fault == 'zip' else 'diskImage']).write_bytes(b'substituted')
    elif fault in ('notary', 'missing-notary'):
        path = folder / 'notary' / (names['archive'] + '.submission.json')
        if fault == 'missing-notary': path.unlink()
        else:
            record = handoff.load(path); record['status'] = 'Rejected'; write(path, record)
    else: metadata.pop('nativeInstallerInteractionTested')
    write(folder / 'HOST-SETUP-CANDIDATE.json', metadata)
    before = {p.name: p.read_bytes() for p in args['dist'].iterdir()}
    with pytest.raises(ValueError): handoff.assemble(**args)
    assert {p.name: p.read_bytes() for p in args['dist'].iterdir()} == before


@pytest.mark.parametrize('member', ['Info.plist', 'Resources/BUILD-INFO.json', 'Resources/Host/delivery.json',
                                   'Resources/Host/host.zip', 'Resources/Host/host.manifest.json'])
def test_setup_checks_embedded_runtime_and_identity_even_with_matching_outer_receipts(setup, member):
    args, folder, metadata = setup
    path = folder / handoff.mac_setup_names('1.2.3', 'darwin-aarch64')['archive']
    changed = 'Amplifier Host Setup.app/Contents/' + member
    with zipfile.ZipFile(path) as archive:
        contents = [(row, archive.read(row)) for row in archive.infolist()]
    with zipfile.ZipFile(path, 'w') as archive:
        for row, content in contents:
            if row.filename == changed:
                content = plistlib.dumps({}) if member.endswith('.plist') else b'{}'
            archive.writestr(row, content)
    bind_assets(folder, metadata)
    with pytest.raises(ValueError): handoff.assemble(**args)


@pytest.mark.parametrize('fault', ['disk-image', 'composer', 'gui-claim', 'workflow'])
def test_publisher_rechecks_setup_bytes_and_original_scope(setup, fault):
    args, _, _ = setup
    result = handoff.assemble(**args)
    proof = result['nativeDelivery']['producers'][0]
    if fault == 'disk-image':
        path = args['dist'] / handoff.mac_setup_names('1.2.3', 'darwin-aarch64')['diskImage']
        path.write_bytes(b'changed after assembly')
    elif fault == 'composer': proof['setup']['composerSource'] = 'f' * 40
    elif fault == 'workflow': proof['setup']['workflow'] = '.github/workflows/other.yml'
    else: proof['setupQualification']['nativeInstallerInteractionTested'] = True
    with pytest.raises(ValueError): handoff.verify_delivery(args['dist'], result, root=args['root'])
