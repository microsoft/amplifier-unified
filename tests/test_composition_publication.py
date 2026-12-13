"""Immutable original-byte append, separate from channel or installer readiness."""
import hashlib
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
import zipfile

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
from scripts import platform_release as publisher
from scripts import package_consumer_bootstrap as bootstrap
from scripts import package_consumer_composition as packaging
from scripts.package_consumer_archive import seal
from amplifier_web import consumer_composition as composition
from test_consumer_composition import selected, asset, application, complete_host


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
    original_qualifier = consumer_release_handoff.qualify_native
    monkeypatch.setattr(consumer_release_handoff, 'qualify_native', qualify)
    owner = SimpleNamespace(run=run, version_at=lambda root: '1.0.0', verify_dist=lambda *a: None,
                            common_application=lambda *a: [app])
    return SimpleNamespace(root=root, dist=dist, app=app, runtime=runtime, recipe=recipe, recipe_path=recipe_path,
        receipt=receipt, recipe_receipt=recipe_receipt, native=native, candidate=candidate, public=public,
        owner=owner, calls=calls, uploads=uploads, fail=fail, missing=missing, digestless=digestless,
        qualification=qualification, original_qualifier=original_qualifier)


def publish(c, **kwargs):
    values = {'recipe_receipt': c.recipe_receipt, 'native_original': c.native, **kwargs}
    return publisher.publish_composition(c.root, 'microsoft/amplifier-unified', 'v1.0.0', 'a' * 40,
                                         c.dist, owner=c.owner, **values)


def sealed_composition(c, tmp_path):
    host = tmp_path / 'composed-host'
    composition.compose(c.app, c.runtime, Path(c.receipt['manifest']['path']), host, recipe=c.recipe)
    value = seal(host, tmp_path / 'sealed-host',
                 expected_sha256=c.recipe['manifest']['sha256'], target=c.recipe['target'])
    archive = c.dist / Path(value['archive']).name
    shutil.copyfile(value['archive'], archive)
    receipt = tmp_path / 'host-archive-result.json'
    receipt.write_text(json.dumps(value))
    return receipt, value, archive


@pytest.mark.parametrize('publication', ['darwin-aarch64', 'darwin-x86_64', 'linux-x86_64'], indirect=True)
def test_sealed_host_appends_exact_composition_without_rebuilding_public_runtime(publication, tmp_path):
    c = publication
    c.recipe['runtime']['url'] = c.recipe['runtime']['url'].replace('/v1.0.0/', '/v0.9.0/')
    c.recipe_path.write_text(json.dumps(c.recipe))
    c.receipt['recipe'] = packaging.file_receipt(c.recipe_path)
    c.recipe_receipt.write_text(json.dumps(c.receipt))
    c.public['v0.9.0'] = {c.runtime.name: c.runtime.read_bytes()}
    originals = {tag: dict(files) for tag, files in c.public.items()}
    receipt, value, archive = sealed_composition(c, tmp_path)
    result = publish(c, native_original=None, host_archive_receipt=receipt)
    assert result['uploaded'] == [archive.name, 'composed.manifest.json', c.recipe_path.name]
    assert not result['channelPromoted'] and not result['installerQualified']
    assert c.public['v1.0.0'][archive.name] == Path(value['archive']).read_bytes()
    assert all(c.public[tag][name] == raw for tag, files in originals.items() for name, raw in files.items())
    assert not c.qualification
    c.uploads.clear()
    assert publish(c, native_original=None, host_archive_receipt=receipt)['uploaded'] == []
    assert not c.uploads


@pytest.mark.parametrize('in_process', [False, True])
@pytest.mark.parametrize('damage', ['version', 'source', 'revision', 'target', 'manifestSha256',
                                  'archive-name', 'manifest-name', 'missing', 'digest',
                                  'member', 'symlink', 'public-conflict'])
def test_sealed_host_refuses_changed_binding_or_bytes_before_upload(publication, tmp_path, damage, in_process):
    c = publication
    receipt, value, archive = sealed_composition(c, tmp_path)
    if damage in {'version', 'source', 'revision', 'target', 'manifestSha256'}:
        value[damage] = 'different'
    elif damage in {'archive-name', 'manifest-name'}:
        value[damage.removesuffix('-name')] = 'unselected-file.zip'
    elif damage == 'missing':
        archive.unlink()
    elif damage == 'digest':
        archive.write_bytes(b'changed')
    elif damage == 'member':
        # Rehashing a corrupted ZIP must not substitute for full inventory proof.
        with zipfile.ZipFile(archive) as package:
            entries = [(info, package.read(info)) for info in package.infolist()]
        with zipfile.ZipFile(archive, 'w') as package:
            for info, raw in entries:
                package.writestr(info, b'x' * len(raw) if info.filename == 'python/bin/python3.13' else raw)
        value['sha256'] = publisher.sha(archive)
    elif damage == 'symlink':
        archive.unlink(); archive.symlink_to(value['archive'])
    else:
        c.public['v1.0.0'][archive.name] = b'occupied immutable name'
    receipt.write_text(json.dumps(value))
    with pytest.raises((ValueError, OSError)):
        publish(c, host_archive_receipt=receipt, sealed_archive=value if in_process else None)
    assert not c.uploads


def test_same_invocation_seal_reuses_member_validation_but_independent_publisher_does_not(
        publication, tmp_path, monkeypatch):
    c = publication
    c.recipe['runtime']['url'] = c.recipe['runtime']['url'].replace('/v1.0.0/', '/v0.9.0/')
    c.recipe_path.write_text(json.dumps(c.recipe))
    c.receipt['recipe'] = packaging.file_receipt(c.recipe_path)
    c.recipe_receipt.write_text(json.dumps(c.receipt))
    c.public['v0.9.0'] = {c.runtime.name: c.runtime.read_bytes()}
    name = f'amplifier-unified-1.0.0-{c.recipe["target"]}.zip'
    reads = []
    original = zipfile.ZipFile.open

    def counted(package, entry, mode='r', *args, **kwargs):
        if mode == 'r' and package.filename and Path(package.filename).name == name:
            reads.append(entry.filename if isinstance(entry, zipfile.ZipInfo) else entry)
        return original(package, entry, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'open', counted)
    receipt, value, archive = sealed_composition(c, tmp_path)
    manifest = json.loads(Path(c.receipt['manifest']['path']).read_bytes())
    members = {row['path'] for row in manifest['files']}
    assert set(reads) == members | {'bundle.json'}  # Real extraction still checked every member.
    reads.clear()
    publish(c, native_original=None, host_archive_receipt=receipt, sealed_archive=value)
    assert reads == []
    assert c.public['v1.0.0'][name] == archive.read_bytes()
    assert c.uploads[-1] == c.recipe_path.name  # Recipe still follows verified payload publication.

    # A new invocation has only JSON; it independently decompresses/hashes every member.
    c.uploads.clear()
    publish(c, native_original=None, host_archive_receipt=receipt)
    assert set(reads) == members | {'bundle.json'}
    assert len(reads) == len(members) + 1
    assert c.uploads == []


def test_serialized_receipt_cannot_skip_archive_validation(publication, tmp_path):
    receipt, value, _ = sealed_composition(publication, tmp_path)
    with pytest.raises(ValueError, match='validation differs'):
        publish(publication, host_archive_receipt=receipt, sealed_archive=json.loads(json.dumps(value)))
    with pytest.raises(ValueError, match='exact archive receipt'):
        publish(publication, sealed_archive=value)
    assert not publication.uploads


def test_in_process_validation_keeps_publication_mutation_guard(publication, tmp_path, monkeypatch):
    c = publication
    receipt, value, archive = sealed_composition(c, tmp_path)
    matching = publisher.matching_asset
    # Occupied immutable archive passes its public readback; a concurrent local
    # change after validation must still refuse before any upload.
    c.public['v1.0.0'][archive.name] = archive.read_bytes()

    def changed(repository, tag, path, item, *, owner):
        matching(repository, tag, path, item, owner=owner)
        if path == archive:
            path.write_bytes(path.read_bytes() + b'changed after validation')

    monkeypatch.setattr(publisher, 'matching_asset', changed)
    with pytest.raises(ValueError, match='changed during publication'):
        publish(c, host_archive_receipt=receipt, sealed_archive=value)
    assert not c.uploads


def test_sealed_host_does_not_replace_required_runtime_provenance(publication, tmp_path):
    c = publication
    receipt, _, _ = sealed_composition(c, tmp_path)
    with pytest.raises(ValueError, match='original qualified native producer'):
        publish(c, native_original=None, host_archive_receipt=receipt)
    with pytest.raises(ValueError, match='exact composition receipt'):
        publish(c, recipe_receipt=None, host_archive_receipt=receipt)
    assert not c.uploads


def test_uncertain_sealed_host_upload_reuses_exact_original_on_reentry(publication, tmp_path):
    c = publication
    receipt, _, archive = sealed_composition(c, tmp_path)
    c.fail[0] = archive.name
    with pytest.raises(RuntimeError, match='Uncertain'):
        publish(c, host_archive_receipt=receipt)
    assert c.recipe_path.name not in c.public['v1.0.0']
    c.fail[0] = None
    publish(c, host_archive_receipt=receipt)
    assert c.uploads.count(archive.name) == 1
    assert c.uploads[-1] == c.recipe_path.name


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
                                  'amplifier-release-1.0.0-linux-x86_64-1.json'])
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


def public_runtime_origin(c, tmp_path):
    """Retain an older public split with the historical application-version pin."""
    inputs = tmp_path / 'old-native'; inputs.mkdir()
    origin = tmp_path / 'old-dist'; origin.mkdir()
    app, descriptor = application(inputs, version='0.9.0', revision='b' * 40)
    host, _ = complete_host(inputs, app, descriptor, c.recipe['target'])
    app.rename(origin / 'amplifier-application-0.9.0.zip')
    app = origin / 'amplifier-application-0.9.0.zip'
    split = composition._runtime_from_host(host, app,
        expected_manifest_sha256=publisher.sha(host / 'bundle.json'), target=c.recipe['target'])
    split['composition']['applicationVersion'] = '0.9.0'
    split['composition']['inputSha256'] = composition.runtime_input_digest(
        split, split['composition']['applicationContract'], application_version='0.9.0')
    runtime = origin / f'amplifier-runtime-0.9.0-{c.recipe["target"]}.zip'
    composition._write_zip(runtime, {row['path']: host / row['path'] for row in split['files']}, 'bundle.json', split)
    result = packaging.release(app, runtime, origin, application_url=asset(app, 'v0.9.0')['url'],
        runtime_url=asset(runtime, 'v0.9.0')['url'], manifest_url=composition.RELEASE_URL + 'v0.9.0/composed.manifest.json',
        runtime_input_sha256=split['composition']['inputSha256'], sequence=1)
    origin_recipe = Path(result['recipe']['path'])
    recipe = json.loads(origin_recipe.read_bytes())
    c.public['v0.9.0'] = {p.name: p.read_bytes() for p in origin.iterdir()}
    reconstructed = inputs / 'composed'
    composition.compose(app, runtime, origin / 'composed.manifest.json', reconstructed, recipe=recipe)
    c.runtime.unlink()
    composition.package_runtime(reconstructed, app, c.runtime,
        expected_manifest_sha256=recipe['manifest']['sha256'], target=c.recipe['target'])
    refresh_composition(c)
    return origin_recipe


def refresh_composition(c):
    c.recipe_path.unlink()
    Path(c.receipt['manifest']['path']).unlink()
    _, value = composition._read_runtime_manifest(c.runtime)
    c.receipt = packaging.release(c.app, c.runtime, c.dist, application_url=asset(c.app)['url'],
        runtime_url=asset(c.runtime)['url'], manifest_url=composition.RELEASE_URL + 'v1.0.0/composed.manifest.json',
        runtime_input_sha256=value['composition']['inputSha256'], sequence=2)
    c.recipe_receipt.write_text(json.dumps(c.receipt))
    c.recipe_path = Path(c.receipt['recipe']['path'])
    c.recipe = json.loads(c.recipe_path.read_bytes())


def retained_private_runtime(c, tmp_path, monkeypatch):
    """An older qualified producer whose runtime has never been published."""
    from amplifier_web.app_component_graph import digest
    import consumer_release_handoff
    old = tmp_path / 'private-original'; old.mkdir()
    app, descriptor = application(old, version='0.9.0', revision='b' * 40)
    host, manifest = complete_host(old, app, descriptor, c.recipe['target'])
    shutil.rmtree(c.native); c.native.mkdir()
    candidate = seal(host, c.native / 'archive',
        expected_sha256=publisher.sha(host / 'bundle.json'), target=c.recipe['target'])
    original_composition = c.native / 'composition'; original_composition.mkdir()
    app.rename(original_composition / 'amplifier-application-0.9.0.zip')
    app = original_composition / 'amplifier-application-0.9.0.zip'
    c.runtime.unlink()
    c.runtime = c.dist / f'amplifier-runtime-0.9.0-{c.recipe["target"]}.zip'
    runtime = composition.package_runtime(host, app, c.runtime,
        expected_manifest_sha256=candidate['manifestSha256'], target=c.recipe['target'])
    candidate['composition'] = {
        'application': {'name': app.name, 'sha256': publisher.sha(app), 'size': app.stat().st_size},
        'runtime': {'name': c.runtime.name, 'sha256': publisher.sha(c.runtime), 'size': c.runtime.stat().st_size,
                    'inputSha256': runtime['composition']['inputSha256']},
        'completeManifestSha256': candidate['manifestSha256']}
    inputs = c.native / 'inputs'; inputs.mkdir()
    worker_url = 'https://example.invalid/worker.whl'
    (inputs / 'uv.lock').write_text('[[package]]\nname="worker"\nversion="2.0.0"\n'
        'source={registry="https://example.invalid"}\nwheels=[{url=' + json.dumps(worker_url)
        + ',hash="sha256:' + 'b' * 64 + '"}]\n')
    (inputs / 'wheel-receipts.json').write_text(json.dumps({'worker': {'sha256': 'b' * 64,
        'acquisition': {'url': worker_url, 'sha256': 'b' * 64}}}))
    (inputs / 'materialization.json').write_text(json.dumps({'target': manifest['target'],
        'app': {'revision': manifest['source'], 'version': manifest['version'],
                'wheel_sha256': descriptor['wheel']['sha256']},
        'lock_sha256': publisher.sha(inputs / 'uv.lock'),
        'files': {'wheel-receipts.json': publisher.sha(inputs / 'wheel-receipts.json')}}))
    graph = [{'name': 'amplifier-unified', 'version': '0.9.0',
              'url': 'https://github.com/microsoft/amplifier-unified', 'revision': 'b' * 40},
             {'name': 'worker', 'version': '2.0.0'}]
    candidate['qualification'] = {'schema_version': 1, 'manifestSha256': candidate['manifestSha256'],
        'materializationSha256': publisher.sha(inputs / 'materialization.json'),
        'runtime': {'probe': {'ok': True, 'isolated': True, 'packageInEnvironment': True,
            'frontendPresent': True, 'loginAvailable': True, 'workerImportsAvailable': True,
            'version': '0.9.0', 'stage': 'complete'},
            'componentGraph': graph, 'componentDigest': digest(graph), 'extras': []}}
    (c.native / 'candidate.json').write_text(json.dumps(candidate))
    (original_composition / 'inputs.json').write_text(json.dumps(candidate['composition']))
    c.candidate = candidate
    def qualify(folder, **kwargs):
        c.qualification.append((folder, kwargs))
        return c.original_qualifier(folder, **kwargs)
    monkeypatch.setattr(consumer_release_handoff, 'qualify_native', qualify)
    refresh_composition(c)
    return app


@pytest.mark.parametrize('publication', ['linux-aarch64', 'linux-x86_64', 'windows-aarch64', 'windows-x86_64'], indirect=True)
def test_first_publication_reuses_older_private_native_proof_without_rewriting_it(publication, tmp_path, monkeypatch):
    c = publication; old_app = retained_private_runtime(c, tmp_path, monkeypatch)
    originals = {p.relative_to(c.native): p.read_bytes() for p in c.native.rglob('*') if p.is_file()}
    old_runtime = c.runtime.read_bytes()
    assert publish(c)['published']
    assert c.qualification == [(c.native, {'source': 'b' * 40, 'version': '0.9.0', 'target': c.recipe['target']})]
    assert c.public['v1.0.0'][c.runtime.name] == old_runtime
    assert c.uploads == [c.runtime.name, 'composed.manifest.json', c.recipe_path.name]
    assert old_app.name not in c.public['v1.0.0'] and 'v0.9.0' not in c.public
    assert c.recipe['version'] == '1.0.0' and c.recipe['revision'] == 'a' * 40
    assert originals == {p.relative_to(c.native): p.read_bytes() for p in c.native.rglob('*') if p.is_file()}


@pytest.mark.parametrize('damage', ['missing-app', 'changed-app', 'substituted-app', 'original-archive',
                                  'original-source', 'original-version', 'input-digest',
                                  'locked-input', 'graph', 'runtime-members'])
def test_older_private_runtime_refuses_changed_proof_before_upload(publication, tmp_path, monkeypatch, damage):
    from amplifier_web.app_component_graph import digest
    c = publication; old_app = retained_private_runtime(c, tmp_path, monkeypatch)
    if damage == 'missing-app': old_app.unlink()
    elif damage == 'changed-app': old_app.write_bytes(b'changed original')
    elif damage == 'substituted-app':
        other = tmp_path / 'other-app'; other.mkdir()
        replacement, _ = application(other, version='0.9.0', revision='e' * 40)
        old_app.write_bytes(replacement.read_bytes())
        c.candidate['composition']['application'].update(sha256=publisher.sha(old_app), size=old_app.stat().st_size)
    elif damage == 'original-archive': Path(c.candidate['archive']).write_bytes(b'changed original')
    elif damage == 'original-source': c.candidate['source'] = 'e' * 40
    elif damage == 'original-version': c.candidate['version'] = '0.8.0'
    elif damage == 'input-digest': c.candidate['composition']['runtime']['inputSha256'] = 'f' * 64
    elif damage == 'locked-input': (c.native / 'inputs/uv.lock').write_text('changed original')
    elif damage == 'graph':
        qualified = c.candidate['qualification']['runtime']
        qualified['componentGraph'][-1]['version'] = '3.0.0'
        qualified['componentDigest'] = digest(qualified['componentGraph'])
    else:
        with zipfile.ZipFile(c.runtime) as archive:
            value = json.loads(archive.read('bundle.json'))
            contents = {row['path']: archive.read(row['path']) for row in value['files']}
        contents[value['python']] += b'changed native bytes'
        value['files'] = [composition._facts(row['path'], contents[row['path']], row['mode']) for row in value['files']]
        c.runtime.unlink(); composition._write_zip(c.runtime, contents, 'bundle.json', value)
        c.candidate['composition']['runtime'].update(sha256=publisher.sha(c.runtime), size=c.runtime.stat().st_size)
        refresh_composition(c)
    (c.native / 'candidate.json').write_text(json.dumps(c.candidate))
    (c.native / 'composition/inputs.json').write_text(json.dumps(c.candidate['composition']))
    with pytest.raises((ValueError, FileNotFoundError)):
        publish(c)
    assert not c.uploads


@pytest.mark.parametrize('publication', sorted(composition.bundles.TARGETS), indirect=True)
def test_resplit_keeps_original_native_bytes_and_provenance_without_native_archive(publication, tmp_path):
    c = publication; origin = public_runtime_origin(c, tmp_path)
    original_public = dict(c.public['v0.9.0'])
    shutil.rmtree(c.native)  # Original full-payload duplicates need not be retained.
    _, value = composition._read_runtime_manifest(c.runtime)
    assert value['version'] == '0.9.0' and value['source'] == 'b' * 40
    assert value['composition']['applicationVersion'] is None
    result = publish(c, native_original=None, runtime_origin_recipe=origin)
    assert result['published'] and not result['installerQualified'] and not result['channelPromoted']
    assert c.qualification == []
    assert c.uploads == [c.runtime.name, 'composed.manifest.json', c.recipe_path.name]
    assert c.public['v0.9.0'] == original_public
    assert publish(c, native_original=None, runtime_origin_recipe=origin)['uploaded'] == []


@pytest.mark.parametrize('asset_key', ['recipe', 'application', 'runtime', 'manifest'])
@pytest.mark.parametrize('damage', ['missing-public', 'changed-public', 'changed-local'])
def test_resplit_requires_all_original_public_bytes_before_upload(publication, tmp_path, asset_key, damage):
    c = publication; origin = public_runtime_origin(c, tmp_path)
    recipe = json.loads(origin.read_bytes())
    path = origin if asset_key == 'recipe' else origin.parent / recipe[asset_key]['url'].rsplit('/', 1)[-1]
    if damage == 'missing-public': del c.public['v0.9.0'][path.name]
    elif damage == 'changed-public': c.public['v0.9.0'][path.name] += b'changed'
    else: path.write_bytes(b'{}')
    with pytest.raises(ValueError):
        publish(c, native_original=None, runtime_origin_recipe=origin)
    assert not c.uploads


@pytest.mark.parametrize('damage', ['same-tag', 'wrong-target', 'wrong-source', 'new-release-input', 'unpublished-location'])
def test_resplit_refuses_invalid_origin_selection(publication, tmp_path, damage):
    c = publication; origin = public_runtime_origin(c, tmp_path)
    if damage == 'same-tag': origin = c.recipe_path
    elif damage == 'unpublished-location':
        original = c.owner.run
        def changed(*args, **kwargs):
            value = original(*args, **kwargs)
            if args[:2] == ('gh', 'api') and '/releases/2/assets?' in args[2]:
                records = json.loads(value)
                records[0]['browser_download_url'] = 'https://example.org/untrusted'
                return json.dumps(records)
            return value
        c.owner.run = changed
    else:
        value = json.loads(origin.read_bytes())
        if damage == 'wrong-target': value['target'] = 'windows-aarch64'
        elif damage == 'wrong-source': value['revision'] = 'c' * 40
        else: value['runtime']['url'] = value['runtime']['url'].replace('/v0.9.0/', '/v1.0.0/')
        origin.write_text(json.dumps(value))
        c.public['v0.9.0'][origin.name] = origin.read_bytes()
    with pytest.raises(ValueError):
        publish(c, native_original=None, runtime_origin_recipe=origin)
    assert not c.uploads


@pytest.mark.parametrize('publication', ['darwin-aarch64'], indirect=True)
@pytest.mark.parametrize('damage', ['payload', 'signing', 'native-source'])
def test_resplit_refuses_rebound_native_bytes_or_signing(publication, tmp_path, damage):
    c = publication; origin = public_runtime_origin(c, tmp_path)
    with zipfile.ZipFile(c.runtime) as archive:
        value = json.loads(archive.read('bundle.json'))
        contents = {row['path']: archive.read(row['path']) for row in value['files']}
    if damage == 'payload':
        contents[value['python']] += b'changed'
        value['files'] = [composition._facts(row['path'], contents[row['path']], row['mode']) for row in value['files']]
    elif damage == 'signing': value['build_inputs']['signing']['identity'] = 'a different identity'
    else: value['source'] = 'c' * 40
    value['composition']['inputSha256'] = composition.runtime_input_digest(
        value, value['composition']['applicationContract'], application_version=None)
    c.runtime.unlink()
    composition._write_zip(c.runtime, contents, 'bundle.json', value)
    refresh_composition(c)  # Self-consistent new declarations cannot replace original proof.
    with pytest.raises(ValueError, match='final complete host'):
        publish(c, native_original=None, runtime_origin_recipe=origin)
    assert not c.uploads


def test_resplit_public_proof_digest_fallback_downloads_each_exact_original(publication, tmp_path):
    c = publication; origin = public_runtime_origin(c, tmp_path); c.digestless[0] = True
    publish(c, native_original=None, runtime_origin_recipe=origin)
    downloads = [row for row in c.calls if row[:4] == ('gh', 'release', 'download', 'v0.9.0')]
    assert {row[row.index('--pattern') + 1] for row in downloads} == set(c.public['v0.9.0'])


@pytest.mark.parametrize('invalid', ['both-proofs', 'no-composition', 'unchanged-reuse'])
def test_runtime_origin_option_cannot_bypass_other_publication_modes(publication, tmp_path, invalid):
    c = publication; origin = public_runtime_origin(c, tmp_path)
    kwargs = {'runtime_origin_recipe': origin, 'native_original': None}
    if invalid == 'both-proofs': kwargs['native_original'] = c.native
    elif invalid == 'no-composition': kwargs['recipe_receipt'] = None
    else:
        c.recipe['runtime']['url'] = c.recipe['runtime']['url'].replace('/v1.0.0/', '/v0.9.0/')
        c.recipe_path.write_text(json.dumps(c.recipe))
        c.receipt['recipe'] = packaging.file_receipt(c.recipe_path)
        c.recipe_receipt.write_text(json.dumps(c.receipt))
    with pytest.raises(ValueError):
        publish(c, **kwargs)
    assert not c.uploads


def original_bootstrap(c, tmp_path):
    path = c.dist / 'amplifier-unified-bootstrap.pyz'
    receipt = bootstrap.build(path, version='1.0.0', source='a' * 40, root=c.root)
    selected = tmp_path / 'bootstrap-result.json'; selected.write_text(json.dumps(receipt))
    return path, selected


def complete_native(c, tmp_path):
    common, bootstrap_receipt = original_bootstrap(c, tmp_path)
    from test_composed_release_producer import native_inputs
    executable, receipt_path, receipt = native_inputs(c.dist, Path(c.receipt['manifest']['path']))
    receipt.update(source='a' * 40, bootstrapSha256=publisher.sha(common))
    if c.recipe['target'].startswith('linux-'):
        original = executable
        executable = original.with_suffix('.deb')
        original.rename(executable)
        receipt.update(kind='ubuntu-complete-installer', installsNativeClient=True,
                       installsApplication=False, changesUserData=False,
                       python={'target': bootstrap.TARGETS[c.recipe['target']],
                               'archive_sha256': bootstrap.python_asset(c.recipe['target'], root=c.root)['sha256']})
        receipt['desktop'].update(entrypoint='/usr/bin/amplifier-desktop', sha256='f' * 64, depends='python3')
    receipt_path.write_text(json.dumps(receipt))
    host = {'version': c.recipe['version'], 'source': c.recipe['revision'], 'target': c.recipe['target']}
    c.recipe['native'] = packaging.native_installer(executable, receipt_path, asset(executable)['url'],
                                                  host, c.recipe['manifest']['sha256'])
    c.recipe_path.write_text(json.dumps(c.recipe))
    c.receipt['recipe'] = packaging.file_receipt(c.recipe_path)
    c.recipe_receipt.write_text(json.dumps(c.receipt))
    return executable, receipt_path, bootstrap_receipt


@pytest.mark.parametrize('publication', ['windows-x86_64', 'linux-aarch64'], indirect=True)
def test_native_recipe_uploads_verified_final_installer_before_recipe(publication, tmp_path):
    c = publication
    executable, receipt, bootstrap_receipt = complete_native(c, tmp_path)
    result = publish(c, bootstrap_receipt=bootstrap_receipt, installer_receipts=[receipt])
    assert c.uploads.index(executable.name) < c.uploads.index(c.recipe_path.name)
    assert not result['installerQualified'] and not result['channelPromoted']
    c.uploads.clear()
    assert publish(c)['uploaded'] == []  # Exact existing public installer is reusable.


@pytest.mark.parametrize('publication', ['windows-x86_64', 'linux-aarch64'], indirect=True)
@pytest.mark.parametrize('damage', ['unpublished', 'different-public', 'changed-host', 'changed-native'])
def test_native_recipe_cannot_publish_without_its_exact_installer(publication, tmp_path, damage):
    c = publication
    executable, receipt, bootstrap_receipt = complete_native(c, tmp_path)
    options = {}
    if damage == 'different-public':
        c.public['v1.0.0'][executable.name] = b'changed public installer'
    elif damage in {'changed-host', 'changed-native'}:
        value = json.loads(receipt.read_bytes())
        value['host' if damage == 'changed-host' else 'desktop']['source'] = 'e' * 40
        receipt.write_text(json.dumps(value))
        options = {'bootstrap_receipt': bootstrap_receipt, 'installer_receipts': [receipt]}
    with pytest.raises(ValueError):
        publish(c, **options)
    assert not c.uploads


@pytest.mark.parametrize('publication', ['windows-x86_64'], indirect=True)
def test_unconfirmed_native_upload_keeps_recipe_private_and_retry_reuses_original(publication, tmp_path):
    c = publication
    executable, receipt, bootstrap_receipt = complete_native(c, tmp_path)
    c.fail[0] = executable.name
    options = {'bootstrap_receipt': bootstrap_receipt, 'installer_receipts': [receipt]}
    with pytest.raises(RuntimeError, match='Uncertain'):
        publish(c, **options)
    assert c.recipe_path.name not in c.public['v1.0.0']
    c.fail[0] = None
    publish(c, **options)
    assert c.uploads.count(executable.name) == 1
    assert c.uploads[-1] == c.recipe_path.name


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
        '--bootstrap-receipt', 'bootstrap.json', '--installer-receipt', 'deb.json', '--installer-receipt', 'pkg.json',
        '--host-archive-receipt', 'sealed-host.json'])
    release.main()
    args, kwargs = calls[0]
    assert args[:4] == (tmp_path, 'microsoft/amplifier-unified', 'v1.0.0', 'a' * 40)
    assert kwargs['recipe_receipt'] == Path('recipe.json') and kwargs['native_original'] == Path('native')
    assert kwargs['bootstrap_receipt'] == Path('bootstrap.json')
    assert kwargs['host_archive_receipt'] == Path('sealed-host.json')
    assert kwargs['installer_receipts'] == [Path('deb.json'), Path('pkg.json')]
    assert json.loads(capsys.readouterr().out) == {'published': True}


def test_cli_selects_public_runtime_origin_instead_of_native_original(monkeypatch, tmp_path, capsys):
    from scripts import release
    import platform_release
    calls = []
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(platform_release, 'publish_composition', lambda *a, **k: calls.append(k) or {})
    args = ['release.py', 'publish-composition', '--recipe-receipt', 'new.json',
            '--runtime-origin-recipe', 'old/amplifier-release-0.9.0-linux-x86_64.json']
    monkeypatch.setattr(sys, 'argv', args)
    release.main()
    assert calls[0]['runtime_origin_recipe'] == Path(args[-1]) and calls[0]['native_original'] is None
    monkeypatch.setattr(sys, 'argv', [*args, '--native-original', 'native'])
    with pytest.raises(SystemExit) as refusal:
        release.main()
    assert refusal.value.code == 2 and len(calls) == 1


def test_new_native_runtime_publication_verifies_complete_archive_in_memory(publication, monkeypatch):
    from amplifier_web import consumer_bundles as bundles
    monkeypatch.setattr(bundles, 'stage_archive',
                        lambda *args, **kwargs: pytest.fail('publish_composition should verify archives in memory'))
    result = publish(publication)
    assert result['published'] is True and publication.recipe_path.name in result['uploaded']
