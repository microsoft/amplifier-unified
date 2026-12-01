"""Immutable original-byte append, separate from channel or installer readiness."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
from scripts import platform_release as publisher
from scripts import package_consumer_bootstrap as bootstrap
from scripts import package_consumer_composition as packaging
from scripts.package_consumer_archive import seal
from amplifier_web import consumer_composition as composition
from test_consumer_composition import selected, asset


@pytest.fixture
def publication(tmp_path, monkeypatch, request):
    root, dist = tmp_path / 'source', tmp_path / 'dist'
    root.mkdir(); dist.mkdir()
    (root / 'amplifier_web').mkdir()
    for name in bootstrap.MODULES:
        (root / 'amplifier_web' / (name + '.py')).write_text('# selected source\n')
    (root / 'LICENSE').write_text('Fixture license')
    (root / 'packaging/consumer/python').mkdir(parents=True)
    shutil.copyfile(bootstrap.ROOT / 'packaging/consumer/python/lock.json', root / 'packaging/consumer/python/lock.json')
    target = getattr(request, 'param', 'linux-x86_64')
    app, runtime, manifest, recipe, host, original = selected(tmp_path, target=target)
    app.rename(dist / 'amplifier-application-1.0.0.zip'); app = dist / 'amplifier-application-1.0.0.zip'
    shutil.copyfile(tmp_path / 'amplifier_unified-1.0.0-py3-none-any.whl', dist / 'amplifier_unified-1.0.0-py3-none-any.whl')
    (dist / 'amplifier_unified-1.0.0.tar.gz').write_bytes(b'original source archive')
    runtime.rename(dist / f'amplifier-runtime-1.0.0-{target}.zip'); runtime = dist / f'amplifier-runtime-1.0.0-{target}.zip'
    manifest.unlink()
    _, runtime_descriptor = composition._read_runtime_manifest(runtime)
    runtime_input = runtime_descriptor['composition']['inputSha256']
    receipt = packaging.release(app, runtime, dist, application_url=asset(app)['url'],
        runtime_url=asset(runtime)['url'], manifest_url=composition.RELEASE_URL + 'v1.0.0/' + manifest.name,
        runtime_input_sha256=runtime_input, sequence=1)
    recipe_path = dist / Path(receipt['recipe']['path']).name
    recipe = json.loads(recipe_path.read_bytes())
    recipe_receipt = tmp_path / 'recipe-result.json'
    recipe_receipt.write_text(json.dumps(receipt))
    native = tmp_path / 'native'; native.mkdir()
    candidate = seal(host, native / 'archive', expected_sha256=publisher.sha(host / 'bundle.json'), target=target)
    candidate['composition'] = {'application': {'name': app.name, **{k: recipe['application'][k] for k in ('sha256', 'size')}},
        'runtime': {'name': runtime.name, **{k: recipe['runtime'][k] for k in ('sha256', 'size')}, 'inputSha256': runtime_input},
        'completeManifestSha256': candidate['manifestSha256']}
    (native / 'candidate.json').write_text(json.dumps(candidate))
    (native / 'composition').mkdir()
    (native / 'composition/inputs.json').write_text(json.dumps(candidate['composition']))
    calls, uploads, qualification = [], [], []
    fail, missing, digestless = [None], [None], [False]
    public = {'v1.0.0': {p.name: p.read_bytes() for p in dist.iterdir() if p in (
        app, dist / 'amplifier_unified-1.0.0-py3-none-any.whl', dist / 'amplifier_unified-1.0.0.tar.gz')}}
    tags = {'v1.0.0': 1, 'v0.9.0': 2}
    def run(*args, **kwargs):
        calls.append(args)
        if args[:3] == ('git', 'rev-parse', 'HEAD'): return 'a' * 40
        if args[:2] == ('git', 'ls-remote'): return 'a' * 40 + '\trefs/tags/v1.0.0'
        if args[:2] == ('gh', 'api'):
            endpoint = args[2]
            if '/actions/runs/' in endpoint:
                return json.dumps({'id': 123, 'run_attempt': 4, 'head_sha': 'd' * 40,
                    'repository': {'full_name': 'microsoft/amplifier-client-macos'},
                    'head_repository': {'full_name': 'microsoft/amplifier-client-macos'},
                    'path': '.github/workflows/signed-host-candidate.yml', 'status': 'completed', 'conclusion': 'success'})
            if '/commits/' in endpoint:
                return json.dumps({'sha': endpoint.rsplit('/', 1)[-1]})
            if '/tags/' in endpoint:
                tag = endpoint.rsplit('/', 1)[-1]
                return json.dumps({'id': tags[tag], 'tag_name': tag, 'draft': False, 'prerelease': False})
            tag = next(tag for tag, number in tags.items() if f'/releases/{number}/assets?' in endpoint)
            return json.dumps([{'name': name, 'size': len(raw), 'state': 'uploaded',
                'browser_download_url': 'https://github.com/microsoft/amplifier-unified/releases/download/' + tag + '/' + name,
                'digest': None if digestless[0] else 'sha256:' + hashlib.sha256(raw).hexdigest()}
                for name, raw in public[tag].items() if name != missing[0]])
        if args[:3] == ('gh', 'release', 'download'):
            name = args[args.index('--pattern') + 1]
            (Path(args[args.index('--dir') + 1]) / name).write_bytes(public[args[3]][name])
            return ''
        if args[:3] == ('gh', 'release', 'upload'):
            assert '--clobber' not in args
            path = Path(args[4]); assert path.name not in public[args[3]]
            public[args[3]][path.name] = path.read_bytes(); uploads.append(path.name)
            if fail[0] == path.name:
                raise RuntimeError('Uncertain upload after server accepted original bytes')
            return ''
        pytest.fail('Unexpected publication effect: ' + repr(args))
    def qualify(folder, **kwargs):
        qualification.append((folder, kwargs))
        assert folder == native and kwargs == {'source': 'a' * 40, 'version': '1.0.0', 'target': target}
        return json.loads((native / 'candidate.json').read_bytes()), []
    import consumer_release_handoff
    monkeypatch.setattr(consumer_release_handoff, 'qualify_native', qualify)
    owner = SimpleNamespace(run=run, version_at=lambda root: '1.0.0', verify_dist=lambda *a: None,
                            common_application=lambda *a: [app])
    return SimpleNamespace(root=root, dist=dist, app=app, runtime=runtime, recipe=recipe, recipe_path=recipe_path,
        receipt=receipt, recipe_receipt=recipe_receipt, native=native, candidate=candidate, public=public,
        owner=owner, calls=calls, uploads=uploads, fail=fail, missing=missing, digestless=digestless, qualification=qualification)


def publish(c, **kwargs):
    values = {'recipe_receipt': c.recipe_receipt, 'native_original': c.native, **kwargs}
    return publisher.publish_composition(c.root, 'microsoft/amplifier-unified', 'v1.0.0', 'a' * 40,
                                         c.dist, owner=c.owner, **values)


def test_append_confirms_payloads_before_recipe_and_retry_is_read_only(publication):
    c = publication
    originals = dict(c.public['v1.0.0'])
    result = publish(c)
    assert result['published'] and not result['channelPromoted'] and not result['installerQualified']
    assert c.uploads == [c.runtime.name, 'composed.manifest.json', c.recipe_path.name]
    assert all(c.public['v1.0.0'][name] == raw for name, raw in originals.items())
    c.uploads.clear()
    assert publish(c)['uploaded'] == [] and c.uploads == []
    assert len(c.qualification) == 2
    assert not any('latest' in str(row) or 'delete-asset' in row or 'edit' in row for row in c.calls)


@pytest.mark.parametrize('name', ['amplifier-runtime-1.0.0-linux-x86_64.zip', 'composed.manifest.json',
                                  'amplifier-release-1.0.0-linux-x86_64.json'])
def test_uncertain_upload_retry_confirms_saved_original_without_overwrite(publication, name):
    c = publication; c.fail[0] = name
    with pytest.raises(RuntimeError, match='Uncertain'):
        publish(c)
    c.fail[0] = None
    publish(c)
    assert c.uploads.count(name) == 1
    assert c.uploads[-1] == c.recipe_path.name


@pytest.mark.parametrize('damage', ['public-app', 'runtime-conflict', 'recipe-conflict', 'local-runtime',
                                  'composition-receipt', 'original-archive', 'receipt-source', 'manifest',
                                  'missing-original'])
def test_conflicts_and_changed_originals_refuse_before_any_upload(publication, damage):
    c = publication; kwargs = {}
    if damage == 'public-app': c.public['v1.0.0'][c.app.name] = b'changed'
    elif damage == 'runtime-conflict': c.public['v1.0.0'][c.runtime.name] = b'changed'
    elif damage == 'recipe-conflict': c.public['v1.0.0'][c.recipe_path.name] = b'changed'
    elif damage == 'local-runtime': c.runtime.write_bytes(b'changed')
    elif damage == 'composition-receipt': (c.native / 'composition/inputs.json').write_text('{}')
    elif damage == 'original-archive': Path(c.candidate['archive']).write_bytes(b'changed')
    elif damage == 'receipt-source':
        c.receipt['revision'] = 'b' * 40; c.recipe_receipt.write_text(json.dumps(c.receipt))
    elif damage == 'manifest': (c.dist / 'composed.manifest.json').write_text('{}')
    else: kwargs['native_original'] = None
    with pytest.raises(ValueError):
        publish(c, **kwargs)
    assert not c.uploads


def test_unconfirmed_payload_does_not_expose_recipe(publication):
    c = publication; c.missing[0] = c.runtime.name
    with pytest.raises(ValueError, match='missing'):
        publish(c)
    assert c.recipe_path.name not in c.public['v1.0.0']


def test_public_digest_absence_uses_exact_download_readback(publication):
    c = publication; c.digestless[0] = True
    publish(c)
    assert any(row[:3] == ('gh', 'release', 'download') for row in c.calls)


@pytest.mark.parametrize('damage', ['source', 'tag', 'draft', 'prerelease', 'immutable', 'missing-app', 'unpublished-app'])
def test_selected_public_application_is_required_before_consumer_effects(publication, damage):
    c = publication; original = c.owner.run
    if damage == 'missing-app': c.app.unlink()
    if damage == 'unpublished-app': del c.public['v1.0.0'][c.app.name]
    def changed(*args, **kwargs):
        if damage == 'source' and args[:3] == ('git', 'rev-parse', 'HEAD'): return 'f' * 40
        if damage == 'tag' and args[:2] == ('git', 'ls-remote'): return 'f' * 40 + '\trefs/tags/v1.0.0'
        value = original(*args, **kwargs)
        if damage in {'draft', 'prerelease', 'immutable'} and args[:2] == ('gh', 'api') and '/tags/' in args[2]:
            row = json.loads(value); row[damage] = True; return json.dumps(row)
        return value
    c.owner.run = changed
    with pytest.raises(ValueError):
        publish(c)
    assert not c.uploads


def test_native_qualification_refusal_is_not_reinterpreted_as_upload_readiness(publication, monkeypatch):
    c = publication
    import consumer_release_handoff
    def refuse(*args, **kwargs):
        raise ValueError('Original locked graph failed qualification')
    monkeypatch.setattr(consumer_release_handoff, 'qualify_native', refuse)
    with pytest.raises(ValueError, match='locked graph'):
        publish(c)
    assert not c.uploads


def test_runtime_reuse_requires_existing_official_bytes_and_no_new_native_producer(publication):
    c = publication
    c.recipe['runtime']['url'] = c.recipe['runtime']['url'].replace('/v1.0.0/', '/v0.9.0/')
    c.recipe_path.write_text(json.dumps(c.recipe))
    c.receipt['recipe'] = packaging.file_receipt(c.recipe_path)
    c.recipe_receipt.write_text(json.dumps(c.receipt))
    c.public['v0.9.0'] = {c.runtime.name: c.runtime.read_bytes()}
    publish(c, native_original=None)
    assert c.qualification == [] and c.runtime.name not in c.uploads


def original_bootstrap(c, tmp_path):
    path = c.dist / 'amplifier-unified-bootstrap.pyz'
    receipt = bootstrap.build(path, version='1.0.0', source='a' * 40, root=c.root)
    selected = tmp_path / 'bootstrap-result.json'; selected.write_text(json.dumps(receipt))
    return path, selected


@pytest.mark.parametrize('producer_ending,publisher_ending', [(b'\n', b'\r\n'), (b'\r\n', b'\n')])
def test_bootstrap_original_is_source_bound_and_no_generic_upload_escape(
    publication, tmp_path, producer_ending, publisher_ending,
):
    c = publication
    inputs = [c.root / 'LICENSE', *(c.root / 'amplifier_web' / (name + '.py') for name in bootstrap.MODULES)]
    original_text = {path: path.read_bytes().replace(b'\r\n', b'\n') + b'\n' for path in inputs}
    for path, text in original_text.items():
        path.write_bytes(text.replace(b'\n', producer_ending))
    path, receipt = original_bootstrap(c, tmp_path)
    original_bytes = path.read_bytes()
    for source, text in original_text.items():
        source.write_bytes(text.replace(b'\n', publisher_ending))
    result = publish(c, recipe_receipt=None, bootstrap_receipt=receipt)
    assert result['uploaded'] == [path.name]
    assert path.read_bytes() == original_bytes
    (c.root / 'amplifier_web/consumer_online.py').write_text('# changed source')
    with pytest.raises(ValueError, match='selected source'):
        publish(c, recipe_receipt=None, bootstrap_receipt=receipt)


@pytest.mark.parametrize('kind,target', [('windows-inno-online-bootstrap', 'windows-x86_64'),
                                       ('ubuntu-online-bootstrap', 'linux-aarch64')])
def test_typed_online_installers_bind_bootstrap_and_python_without_readiness_claim(publication, tmp_path, kind, target):
    c = publication; common, receipt = original_bootstrap(c, tmp_path)
    name = f'AmplifierSetup-1.0.0-{target}.exe' if target.startswith('windows-') else 'amplifier-setup-arm64.deb'
    path = c.dist / name; path.write_bytes(b'original compiled package')
    chosen = bootstrap.python_asset(target, root=c.root)
    value = {'schemaVersion': 1, 'kind': kind, 'target': target, 'version': '1.0.0', 'source': 'a' * 40,
             'file': str(path), 'sha256': publisher.sha(path), 'bootstrapSha256': publisher.sha(common),
             'compiled': True, 'pythonArchiveSha256': chosen['sha256'], 'nativeInstallQualified': False,
             'installsApplication': False, 'changesUserData': False,
             'python': {'target': bootstrap.TARGETS[target], 'archive_sha256': chosen['sha256']}}
    installer = tmp_path / 'installer-result.json'; installer.write_text(json.dumps(value))
    result = publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[installer])
    assert result['uploaded'] == [common.name, path.name] and result['installerQualified'] is False
    value['bootstrapSha256'] = 'f' * 64; installer.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='bootstrap'):
        publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[installer])


def test_mac_uses_native_version_and_accepted_original_notary(publication, tmp_path):
    c = publication; common, receipt = original_bootstrap(c, tmp_path)
    path = c.dist / 'Amplifier-Installer.pkg'; path.write_bytes(b'original notarized package')
    value = {'schemaVersion': 1, 'kind': 'amplifier-online-installer-macos', 'nativeSource': 'd' * 40,
        'bootstrapSource': 'a' * 40, 'bootstrapSHA256': publisher.sha(common),
        'pythonLockSHA256': publisher.sha(c.root / 'packaging/consumer/python/lock.json'),
        'architectures': ['arm64', 'x86_64'], 'version': '0.15.0', 'build': '22',
        'asset': {'name': path.name, 'sha256': publisher.sha(path), 'size': path.stat().st_size},
        'notaryRequest': 'original-request', 'signed': True, 'notarized': True,
        'nativeInstallerTested': False, 'machineTrustTested': False, 'browserTested': False, 'publicRelease': False}
    installer = tmp_path / 'ONLINE-INSTALLER.json'; installer.write_text(json.dumps(value))
    notary = tmp_path / 'NOTARY.json'; notary.write_text(json.dumps({'status': 'Accepted', 'id': 'original-request'}))
    result = publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[installer])
    assert result['uploaded'] == [common.name, path.name]
    notary.write_text(json.dumps({'status': 'Accepted', 'id': 'different-request'}))
    with pytest.raises(ValueError, match='notarized'):
        publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[installer])


@pytest.mark.parametrize('publication', ['darwin-aarch64'], indirect=True)
@pytest.mark.parametrize('damage', [None, 'composition', 'signing', 'archive', 'producer-attempt'])
def test_new_mac_runtime_requires_final_signed_original_receipt(publication, damage):
    c = publication
    archive = Path(c.candidate['archive']); manifest = Path(c.candidate['manifest'])
    receipt = {'schema_version': 1, 'product': 'amplifier-unified', 'source': 'a' * 40,
        'version': '1.0.0', 'target': 'darwin-aarch64',
        'producer': {'repository': 'microsoft/amplifier-client-macos', 'revision': 'd' * 40, 'run_id': '123'},
        'producer_run_attempt': '4',
        'original_inputs': {'repository': 'microsoft/amplifier-unified', 'source': 'a' * 40, 'run_id': '100'},
        'signing': {'kind': 'DeveloperID', 'nativeSignaturesVerified': True, 'notarized': True, 'archiveUnchanged': True},
        'qualification': {'firstChatNetworkBlocked': True},
        'archive': {'name': archive.name, 'sha256': publisher.sha(archive), 'bytes': archive.stat().st_size},
        'manifest': {'name': manifest.name, 'sha256': publisher.sha(manifest)},
        'composition': c.candidate['composition']}
    if damage == 'composition': receipt['composition'] = {}
    elif damage == 'signing': receipt['signing']['notarized'] = False
    elif damage == 'archive': receipt['archive']['sha256'] = 'f' * 64
    elif damage == 'producer-attempt': receipt['producer_run_attempt'] = '1'
    (c.native / 'SIGNED-HOST-INFO.json').write_text(json.dumps(receipt))
    if damage:
        with pytest.raises(ValueError):
            publish(c)
        assert not c.uploads
    else:
        assert publish(c)['published']


def test_rendered_shell_binds_exact_public_bootstrap_and_source(publication, tmp_path):
    c = publication; common, receipt = original_bootstrap(c, tmp_path)
    shutil.copyfile(bootstrap.ROOT / 'packaging/consumer/install.sh.in', c.root / 'packaging/consumer/install.sh.in')
    path = c.dist / 'install.sh'
    result = bootstrap.shell(path, archive=common, archive_sha256=publisher.sha(common),
        url=composition.RELEASE_URL + 'v1.0.0/' + common.name, root=c.root)
    shell = tmp_path / 'shell-result.json'; shell.write_text(json.dumps(result))
    assert publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[shell])['uploaded'] == [common.name, path.name]
    path.write_text(path.read_text().replace('/v1.0.0/', '/v0.9.0/'))
    result['sha256'] = publisher.sha(path); shell.write_text(json.dumps(result))
    with pytest.raises(ValueError, match='selected source and public bootstrap'):
        publish(c, recipe_receipt=None, bootstrap_receipt=receipt, installer_receipts=[shell])


def test_changed_selected_file_during_inventory_wait_is_not_uploaded(publication):
    c = publication; original = c.owner.run; queries = [0]
    def changed(*args, **kwargs):
        if args[:2] == ('gh', 'api') and '/assets?' in args[2]:
            queries[0] += 1
            if queries[0] == 2:
                c.recipe_path.write_bytes(b'changed during upload readback')
        return original(*args, **kwargs)
    c.owner.run = changed
    with pytest.raises(ValueError, match='changed during publication'):
        publish(c)
    assert c.recipe_path.name not in c.public['v1.0.0']


def test_cli_routes_only_the_explicit_composition_command(monkeypatch, tmp_path, capsys):
    from scripts import release
    import platform_release
    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(platform_release, 'publish_composition', lambda *a, **k: calls.append((a, k)) or {'published': True})
    monkeypatch.setattr(sys, 'argv', ['release.py', 'publish-composition', '--repository', 'microsoft/amplifier-unified',
        '--tag', 'v1.0.0', '--revision', 'a' * 40, '--recipe-receipt', 'recipe.json', '--native-original', 'native',
        '--bootstrap-receipt', 'bootstrap.json', '--installer-receipt', 'deb.json', '--installer-receipt', 'pkg.json'])
    release.main()
    args, kwargs = calls[0]
    assert args[:4] == (tmp_path, 'microsoft/amplifier-unified', 'v1.0.0', 'a' * 40)
    assert kwargs['recipe_receipt'] == Path('recipe.json') and kwargs['native_original'] == Path('native')
    assert kwargs['bootstrap_receipt'] == Path('bootstrap.json')
    assert kwargs['installer_receipts'] == [Path('deb.json'), Path('pkg.json')]
    assert json.loads(capsys.readouterr().out) == {'published': True}
