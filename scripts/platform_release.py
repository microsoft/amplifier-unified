"""Independent delivery within the canonical publisher, without replacing assets."""
from datetime import datetime, timedelta
import json
import re
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from amplifier_web import release_availability as availability
from consumer_release_handoff import independent_platforms, load, sha


def write_record(path, value):
    raw = (json.dumps(value, indent=2) + '\n').encode()
    if path.exists():
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError('Prepared readiness record differs from original bytes')
    else:
        with path.open('xb') as stream:
            stream.write(raw)
    return path


def application_asset(root, dist, version, revision):
    if not independent_platforms(root):
        return []
    value = {'schemaVersion': 1, 'kind': 'independent-application', 'version': version,
             'source': revision, 'assets': {name: sha(dist / name) for name in (
                 f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz')}}
    availability.application(value, version, revision)
    return [write_record(dist / availability.APPLICATION, value)]


def platform_assets(root, dist, paths, version, revision):
    """Called only after the existing original archive/signing validators pass."""
    if not paths:
        return []
    receipt = load(dist / 'complete-hosts.json')
    result = [path for path in paths if path.name != 'complete-hosts.json']
    delivery = receipt.get('nativeDelivery', {})
    for row in receipt['hosts']:
        target = row['target']
        value = {**receipt, 'kind': 'platform-release', 'hosts': [row], 'nativeDelivery': {
            **delivery, 'producers': [p for p in delivery['producers'] if p['target'] == target],
            'assets': [p for p in delivery['assets'] if p['target'] == target]}}
        availability.platform(value, version, revision, target, receipt['applicationWheelSha256'])
        result.append(write_record(dist / availability.platform_name(version, target), value))
    return result


def publish(root, repository, tag, revision, dist, *, owner):
    """Append one verified platform; the ready record is uploaded last.

    The ordinary workflow concurrency owner serializes this with base publishing.
    A retry observes all existing bytes before adding anything. Names on a
    version release are never deleted, overwritten or reused for different
    bytes, including after failure. The one removal is a superseded discovery
    advertisement on the bridge: see prune_advertisements.
    """
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) or not re.fullmatch(r'[a-f0-9]{40}', revision):
        raise ValueError('Invalid platform publication identity')
    if not independent_platforms(root):
        raise ValueError('This source retains the complete legacy release contract')
    if tag != 'v' + owner.version_at(root) or owner.run('git', 'rev-parse', 'HEAD', cwd=root) != revision:
        raise ValueError('Platform publication requires the exact selected release checkout')
    remote = owner.run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}', cwd=root)
    rows = [row.split() for row in remote.splitlines()]
    resolved = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                    rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
    if resolved != revision:
        raise ValueError('Published platform tag differs from the selected source')
    # Channel-aware sources publish immutable files independently. The explicit
    # release.py advertise owner checks every legacy target and Recommended
    # recipe before exposing them to old readers.
    assets_only = (root / 'amplifier_web/consumer_composition.py').is_file()
    if not assets_only:
        bridge = require_bridge(root, repository, tag[1:], owner=owner)
    owner.verify_dist(root, dist, tag[1:], repository, revision)
    application = application_asset(root, dist, tag[1:], revision)[0]
    paths = owner.complete_host_assets(root, dist, tag[1:], revision)
    if not paths:
        raise ValueError('Select a qualified original platform producer')
    # complete_host_assets must use the source-owned independent branch.
    if any(p.name in {'complete-hosts.json', 'SHA256SUMS'} for p in paths):
        raise ValueError('Platform publication cannot replace global release metadata')
    if not assets_only:
        ads = advertisements(dist, tag[1:], revision, bridge, [application, *paths])
        check_advertisements(repository, bridge, ads, owner=owner)
    endpoint = f'repos/{repository}/releases/tags/{tag}'

    def inventory():
        value = json.loads(owner.run('gh', 'api', endpoint))
        if value.get('immutable') is True:
            raise ValueError('GitHub has locked this release; platform assets cannot be appended')
        if value.get('tag_name') != tag or value.get('draft') is not False or value.get('prerelease') is not False:
            raise ValueError('The original application release must already be published')
        assets = value.get('assets', [])
        if not isinstance(assets, list) or len(assets) > 100:
            raise ValueError('Invalid published asset inventory')
        names = [a.get('name') for a in assets]
        if len(set(names)) != len(names):
            raise ValueError('Ambiguous published asset inventory')
        return {a['name']: a for a in assets}

    def matches(path, item):
        if item.get('size') != path.stat().st_size:
            raise ValueError('Published asset differs from the selected original bytes')
        digest = item.get('digest')
        if digest is None:
            with tempfile.TemporaryDirectory(prefix='platform-readback-') as temporary:
                owner.run('gh', 'release', 'download', tag, '--repo', repository,
                          '--pattern', path.name, '--dir', temporary)
                digest = 'sha256:' + sha(Path(temporary) / path.name)
        if digest != 'sha256:' + sha(path):
            raise ValueError('Published asset differs from the selected original bytes')

    existing = inventory()
    # Require the exact original public application bytes, not just a same-version tag.
    for path in [application, *(dist / name for name in load(application)['assets'])]:
        if path.name not in existing:
            raise ValueError('Published independent application proof is missing')
        matches(path, existing[path.name])
    for path in paths:
        if path.name in existing:
            matches(path, existing[path.name])
    markers = [p for p in paths if p.name.endswith('.delivery.json')]
    payloads = [p for p in paths if p not in markers]
    for group in (payloads, markers):
        for path in group:
            if path.name not in existing:
                owner.run('gh', 'release', 'upload', tag, str(path), '--repo', repository)
        existing = inventory()
        for path in group:
            if path.name not in existing:
                raise ValueError('Platform upload outcome is not confirmed; inspect before retry')
            matches(path, existing[path.name])
    removed = [] if assets_only else advertise(
        root, repository, tag, revision, dist, owner=owner, paths=[application, *paths])
    return {'published': True, 'tag': tag, 'source': revision,
            'readiness': [p.name for p in markers], 'existingAssetsUnchanged': True,
            'supersededAdvertisementsRemoved': removed, 'advertised': not assets_only}


def _original_file(dist, row, *, name=None):
    """Read only the named original artifact, never an arbitrary upload path."""
    from amplifier_web.consumer_bundles import _regular
    if not isinstance(row, dict):
        raise ValueError('Invalid original consumer asset receipt')
    selected = name or Path(str(row.get('path', row.get('file', '')))).name
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]*', selected) or selected.endswith('.'):
        raise ValueError('Invalid original consumer asset name')
    path = dist / selected
    size = _regular(path).st_size
    if (not 0 < size <= 8 * 1024 ** 3 or sha(path) != row.get('sha256')
            or ('size' in row and (type(row['size']) is not int or row['size'] != size))):
        raise ValueError('Consumer asset differs from its original producer receipt')
    return path


def _bootstrap_assets(root, dist, receipt, *, version, revision):
    from package_consumer_bootstrap import bootstrap, build
    value = load(receipt)
    if value.get('version') != version or value.get('source') != revision:
        raise ValueError('Bootstrap receipt differs from the selected application source')
    path = _original_file(dist, value, name='amplifier-unified-bootstrap.pyz')
    metadata = bootstrap(path, value['sha256'])
    if metadata.get('source') != revision or metadata.get('version') != version:
        raise ValueError('Bootstrap archive differs from its original receipt')
    # The small deterministic archive contains exactly the selected stdlib
    # owners. A receipt hash alone cannot bind a substituted bootstrap source.
    with tempfile.TemporaryDirectory(prefix='bootstrap-source-') as temporary:
        expected = build(Path(temporary) / path.name, version=version, source=revision, root=root)
    if expected['sha256'] != value['sha256']:
        raise ValueError('Bootstrap bytes differ from the selected source')
    return path


def _installer_asset(root, dist, receipt, bootstrap, *, version, revision, owner, recipe=None):
    from package_consumer_bootstrap import python_asset, TARGETS
    value = load(receipt)
    kind = value.get('kind')
    if set(value) == {'file', 'sha256', 'bootstrapSha256'}:
        from package_consumer_bootstrap import shell
        path = _original_file(dist, value, name='install.sh')
        if value['bootstrapSha256'] != sha(bootstrap):
            raise ValueError('Shell installer differs from the selected bootstrap')
        with tempfile.TemporaryDirectory(prefix='installer-source-') as temporary:
            expected = shell(Path(temporary) / path.name, archive=bootstrap, archive_sha256=sha(bootstrap),
                url=f'https://github.com/microsoft/amplifier-unified/releases/download/v{version}/{bootstrap.name}', root=root)
        if expected['sha256'] != value['sha256']:
            raise ValueError('Shell installer differs from its selected source and public bootstrap')
        return path
    if value.get('schemaVersion') != 1:
        raise ValueError('Invalid online installer receipt')
    if kind == 'amplifier-online-installer-macos':
        notary = load(Path(receipt).parent / 'NOTARY.json')
        if (value.get('bootstrapSource') != revision or value.get('bootstrapSHA256') != sha(bootstrap)
                or value.get('pythonLockSHA256') != sha(root / 'packaging/consumer/python/lock.json')
                or not re.fullmatch(r'[a-f0-9]{40}', str(value.get('nativeSource', '')))
                or value.get('architectures') != ['arm64', 'x86_64']
                or value.get('signed') is not True or value.get('notarized') is not True
                or notary.get('status') != 'Accepted' or not value.get('notaryRequest')
                or notary.get('id') != value['notaryRequest']
                or value.get('asset', {}).get('name') != 'Amplifier-Installer.pkg'):
            raise ValueError('Mac installer differs from its original signed/notarized selection')
        source = json.loads(owner.run('gh', 'api',
            'repos/microsoft/amplifier-client-macos/commits/' + value['nativeSource']))
        if source.get('sha') != value['nativeSource']:
            raise ValueError('Mac installer source is not the selected public native source')
        # This native version is deliberately independent of the app version.
        return _original_file(dist, value['asset'], name='Amplifier-Installer.pkg')
    if (value.get('version') != version or value.get('source') != revision
            or value.get('bootstrapSha256') != sha(bootstrap)):
        raise ValueError('Online installer differs from the selected bootstrap')
    target = value.get('target')
    if kind in {'windows-inno-complete-installer', 'ubuntu-complete-installer'}:
        from package_consumer_composition import native_installer
        if recipe is None or recipe.get('native') is None or recipe['target'] != target:
            raise ValueError('Complete native publication needs its exact native release recipe')
        if kind == 'ubuntu-complete-installer' and (
                target not in {'linux-x86_64', 'linux-aarch64'}
                or value.get('installsApplication') is not False or value.get('changesUserData') is not False
                or value.get('python', {}).get('archive_sha256') != python_asset(target, root=root)['sha256']
                or value['python'].get('target') != TARGETS[target]):
            raise ValueError('Ubuntu installer lacks its exact package-manager inputs')
        native = recipe['native']
        selected_tag, name = native['installer']['url'].rsplit('/', 2)[1:]
        if selected_tag != 'v' + version:
            raise ValueError('A new native installer must belong to the selected release')
        path = _original_file(dist, native['installer'], name=name)
        host = {'version': recipe['version'], 'source': recipe['revision'], 'target': target}
        if native_installer(path, receipt, native['installer']['url'], host,
                            recipe['manifest']['sha256']) != native:
            raise ValueError('The complete installer differs from the native release selection')
        return path
    if kind == 'windows-inno-online-bootstrap':
        if (target not in {'windows-x86_64', 'windows-aarch64'} or value.get('compiled') is not True
                or value.get('pythonArchiveSha256') != python_asset(target, root=root)['sha256']):
            raise ValueError('Inno installer lacks its exact compiled bootstrap inputs')
        name = f'AmplifierSetup-{version}-{target}.exe'
    elif kind == 'ubuntu-online-bootstrap':
        if (target not in {'linux-x86_64', 'linux-aarch64'}
                or value.get('installsApplication') is not False or value.get('changesUserData') is not False
                or value.get('python', {}).get('archive_sha256') != python_asset(target, root=root)['sha256']
                or value['python'].get('target') != TARGETS[target]):
            raise ValueError('Ubuntu installer lacks its exact bootstrap-only inputs')
        name = Path(str(value.get('file', ''))).name
        if not name.endswith('.deb'):
            raise ValueError('Ubuntu installer is not a Debian package')
    else:
        raise ValueError('Unrecognized online installer producer')
    return _original_file(dist, value, name=name)


def _verify_runtime_origin(runtime, origin_recipe, *, version, target, confirmed):
    """Bind a new split to unchanged bytes of an already public composition."""
    from amplifier_web import consumer_composition as composition
    origin_recipe = Path(origin_recipe)
    composition.bundles._regular(origin_recipe)
    original_digest = sha(origin_recipe)
    origin = composition.validate_recipe(load(origin_recipe), target=target)
    tag = 'v' + origin['version']
    if (origin['version'] == version
            or origin_recipe.name != composition.recipe_name(origin)):
        raise ValueError('Runtime origin must be an earlier public composition recipe')
    confirmed(origin_recipe, tag, required=True)
    if sha(origin_recipe) != original_digest:
        raise ValueError('Runtime origin recipe changed during verification')
    paths = {}
    for key in ('application', 'runtime', 'manifest'):
        selected_tag, name = origin[key]['url'][len(composition.RELEASE_URL):].split('/')
        if selected_tag == 'v' + version or (key != 'runtime' and selected_tag != tag):
            raise ValueError('Runtime origin inputs must belong to their original public release')
        paths[key] = _original_file(origin_recipe.parent, origin[key], name=name)
        confirmed(paths[key], selected_tag, required=True)
    # Reuse the canonical composition and split validators. They bind the old
    # application/source, every runtime file and final native signing facts;
    # the new asset name does not claim a new native build or signing operation.
    with tempfile.TemporaryDirectory(prefix='composition-origin-') as temporary:
        host = Path(temporary) / 'host'
        composition.compose(paths['application'], paths['runtime'], paths['manifest'], host, recipe=origin)
        composition.verify_runtime(host, paths['application'], runtime,
            expected_manifest_sha256=origin['manifest']['sha256'], target=target)


def _composition_assets(dist, receipt, native_original, *, version, revision, owner,
                        runtime_origin_recipe=None, confirmed=None):
    from amplifier_web import consumer_composition as composition
    value = load(receipt)
    if (value.get('status') != 'prepared' or value.get('version') != version
            or value.get('revision') != revision or value.get('runtimeRebuilt') is not False):
        raise ValueError('Composition receipt differs from the selected application')
    recipe_path = _original_file(dist, value['recipe'])
    recipe = composition.validate_recipe(load(recipe_path), target=value.get('target'))
    if (recipe_path.name != composition.recipe_name(recipe)
            or any(recipe[key] != value[key] for key in ('version', 'revision', 'sequence'))):
        raise ValueError('Composition recipe differs from the original selection')
    paths, tags = {}, {}
    for key in ('application', 'runtime', 'manifest'):
        address = recipe[key]['url'][len(composition.RELEASE_URL):].split('/')
        tags[key], name = address
        paths[key] = _original_file(dist, recipe[key], name=name)
        if key != 'runtime' and tags[key] != 'v' + version:
            raise ValueError('Application and manifest must belong to the selected release')
    manifest = _original_file(dist, value['manifest'])
    if manifest != paths['manifest']:
        raise ValueError('Composition manifest differs from its producer receipt')
    package, app = composition._application_archive(paths['application'])
    with package:
        _, runtime = composition._read_runtime_manifest(paths['runtime'])
        if (runtime['target'] != recipe['target']
                or manifest.read_bytes() != composition._json(composition.composed_manifest(app, runtime))):
            raise ValueError('Composition manifest differs from its exact application/runtime')
    if runtime_origin_recipe is not None:
        if tags['runtime'] != 'v' + version:
            raise ValueError('Runtime origin proof is only for a newly split runtime')
        _verify_runtime_origin(paths['runtime'], runtime_origin_recipe, version=version,
                               target=recipe['target'], confirmed=confirmed)
    elif tags['runtime'] == 'v' + version:
        if native_original is None:
            raise ValueError('A new runtime needs its original qualified native producer')
        from consumer_release_handoff import qualify_native, selected_signed_host, validate_run
        original = Path(native_original)
        identity = load(original / 'candidate.json')
        original_version, original_source = identity.get('version'), identity.get('source')
        composition._identity(original_version, original_source)
        candidate, _ = qualify_native(original, source=original_source, version=original_version, target=recipe['target'])
        original_app = paths['application']
        if (original_version, original_source) != (version, revision):
            original_app = _original_file(original / 'composition', candidate.get('composition', {}).get('application'),
                name=f'amplifier-application-{original_version}.zip')
        # The old producer proves its own app/runtime split; the current recipe
        # above separately proves compatibility with the newly selected app.
        bound = {'application': {'name': original_app.name, 'sha256': sha(original_app), 'size': original_app.stat().st_size},
                 'runtime': {'name': paths['runtime'].name, **{k: recipe['runtime'][k] for k in ('sha256', 'size')},
                             'inputSha256': runtime['composition']['inputSha256']},
                 'completeManifestSha256': candidate['manifestSha256']}
        if candidate.get('composition') != bound or load(original / 'composition/inputs.json') != bound:
            raise ValueError('Runtime differs from its original native composition receipt')
        if recipe['target'].startswith('darwin-'):
            signed = load(original / 'SIGNED-HOST-INFO.json')
            selected_signed_host(original, target=recipe['target'], source=original_source,
                producer_source=signed['producer']['revision'], producer_run=signed['producer']['run_id'],
                original_run=signed['original_inputs']['run_id'])
            attempt = signed.get('producer_run_attempt')
            if not isinstance(attempt, str) or not re.fullmatch('[1-9][0-9]*', attempt):
                raise ValueError('Select the original signed runtime producer attempt')
            producer = signed['producer']
            observed = json.loads(owner.run('gh', 'api', 'repos/' + producer['repository'] + '/actions/runs/'
                + producer['run_id'] + '/attempts/' + attempt))
            validate_run(observed, {'source': producer['revision'], 'runId': producer['run_id'], 'attempt': int(attempt)},
                         repository=producer['repository'], workflows=('signed-host-candidate.yml',))
            if signed.get('composition') != bound:
                raise ValueError('Runtime differs from its final signed composition receipt')
        archive = original / 'archive' / f'amplifier-unified-{original_version}-{recipe["target"]}.zip'
        # Existing canonical readers verify the complete original and unchanged
        # split, including native signatures in its final inventory. Nothing runs.
        with tempfile.TemporaryDirectory(prefix='composition-original-') as temporary:
            host = Path(temporary) / 'host'
            composition.bundles.stage_archive(archive, host, expected_archive_sha256=candidate['sha256'],
                expected_sha256=candidate['manifestSha256'], target=recipe['target'])
            composition.verify_runtime(host, original_app, paths['runtime'],
                expected_manifest_sha256=candidate['manifestSha256'], target=recipe['target'])
    return recipe_path, recipe, paths, tags


def _composed_host_archive(dist, receipt, recipe, *, sealed_archive=None):
    """Bind a sealed complete ZIP to the already verified app/runtime recipe."""
    from amplifier_web.consumer_bundles import validate_archive
    value = load(receipt)
    name = f'amplifier-unified-{recipe["version"]}-{recipe["target"]}'
    if (any(value.get(key) != expected for key, expected in {
            'version': recipe['version'], 'source': recipe['revision'],
            'revision': recipe['revision'], 'target': recipe['target'],
            'manifestSha256': recipe['manifest']['sha256']}.items())
            or any(not isinstance(value.get(key), str) or Path(value[key]).name != expected
                   for key, expected in (('archive', name + '.zip'),
                                         ('manifest', name + '.manifest.json')))):
        raise ValueError('Sealed host archive differs from the selected composition')
    archive = _original_file(dist, {'sha256': value.get('sha256')}, name=name + '.zip')
    if sealed_archive is None:
        validate_archive(archive, expected_archive_sha256=value['sha256'],
                         expected_sha256=recipe['manifest']['sha256'], target=recipe['target'])
    else:
        from scripts.package_consumer_archive import _SealedArchive
        # _original_file still verifies the complete ZIP hash and regular-file
        # identity. Only the sealer's live extraction result avoids decompressing
        # and hashing all members a second time; a JSON receipt never does.
        if type(sealed_archive) is not _SealedArchive or not sealed_archive.matches(value):
            raise ValueError('Sealed archive validation differs from the selected bytes')
    return archive


def publish_composition(root, repository, tag, revision, dist, *, owner,
                        recipe_receipt=None, native_original=None, runtime_origin_recipe=None,
                        bootstrap_receipt=None, installer_receipts=(), host_archive_receipt=None,
                        sealed_archive=None):
    """Append named original composition/installer assets; never select a channel.

    Uses the same sole publication owner as publish-platform. Recipes become
    public only after every referenced payload is confirmed. Uncertain uploads
    are inspected on reentry; immutable public names are never overwritten.
    """
    from amplifier_web import consumer_composition as composition
    if host_archive_receipt is not None and recipe_receipt is None:
        raise ValueError('A sealed host archive requires its exact composition receipt')
    if sealed_archive is not None and host_archive_receipt is None:
        raise ValueError('In-process archive validation requires its exact archive receipt')
    if runtime_origin_recipe is not None and (native_original is not None or recipe_receipt is None):
        raise ValueError('Select a composition receipt and exactly one runtime provenance source')
    if (repository != 'microsoft/amplifier-unified' or not re.fullmatch(r'[a-f0-9]{40}', revision or '')
            or tag != 'v' + owner.version_at(root)
            or owner.run('git', 'rev-parse', 'HEAD', cwd=root) != revision):
        raise ValueError('Consumer publication requires the exact official selected source')
    if not recipe_receipt and not bootstrap_receipt:
        raise ValueError('Select an original composition or bootstrap receipt')
    remote = owner.run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}', cwd=root)
    rows = [row.split() for row in remote.splitlines()]
    resolved = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                    rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
    if resolved != revision:
        raise ValueError('Published application tag differs from the selected source')
    version = tag[1:]
    common = dist / f'amplifier-application-{version}.zip'
    if common.is_symlink() or not common.is_file():
        raise ValueError('Preserve the original common application; append does not rebuild it')
    owner.verify_dist(root, dist, version, repository, revision)
    app = owner.common_application(root, dist, version, revision)[0]
    inventories = {}
    def inventory(chosen, *, refresh=False):
        if chosen not in inventories or refresh:
            record = json.loads(owner.run('gh', 'api', f'repos/{repository}/releases/tags/{chosen}'))
            if (record.get('tag_name') != chosen or record.get('draft') is not False
                    or record.get('prerelease') is not False):
                raise ValueError('The original application release must already be published')
            if chosen == tag and record.get('immutable') is True:
                raise ValueError('GitHub has locked this release; consumer assets cannot be appended')
            inventories[chosen] = {a['name']: a for a in catalog_assets(repository, record.get('id'), owner=owner)}
        return inventories[chosen]
    existing = inventory(tag)
    def confirmed(path, chosen, *, required=False):
        items = inventory(chosen)
        if path.name not in items:
            if required:
                raise ValueError('Original public application or reused runtime is missing')
            return False
        item = items[path.name]
        expected_url = composition.RELEASE_URL + chosen + '/' + path.name
        if item.get('state') != 'uploaded' or item.get('browser_download_url') != expected_url:
            raise ValueError('Published consumer asset has an unconfirmed public location')
        matching_asset(repository, chosen, path, item, owner=owner)
        return True
    for path in (app, dist / f'amplifier_unified-{version}-py3-none-any.whl', dist / f'amplifier_unified-{version}.tar.gz'):
        confirmed(path, tag, required=True)
    payloads, recipes = [], []
    recipe, native_path, native_tag = None, None, None
    if recipe_receipt:
        selected, recipe, paths, tags = _composition_assets(dist, recipe_receipt, native_original,
            version=version, revision=revision, owner=owner,
            runtime_origin_recipe=runtime_origin_recipe, confirmed=confirmed)
        if paths['application'] != app:
            raise ValueError('Recipe must use the original public common application')
        confirmed(paths['runtime'], tags['runtime'], required=tags['runtime'] != tag)
        if host_archive_receipt is not None:
            payloads.append(_composed_host_archive(dist, host_archive_receipt, recipe,
                                                   sealed_archive=sealed_archive))
        payloads += [paths['manifest']]
        if tags['runtime'] == tag:
            payloads.insert(0, paths['runtime'])
        recipes.append(selected)
        if recipe.get('native') is not None:
            installer = recipe['native']['installer']
            native_tag, name = installer['url'][len(composition.RELEASE_URL):].split('/')
            native_path = _original_file(dist, installer, name=name)
    if bootstrap_receipt:
        bootstrap = _bootstrap_assets(root, dist, bootstrap_receipt, version=version, revision=revision)
        payloads.append(bootstrap)
        payloads.extend(_installer_asset(root, dist, receipt, bootstrap, version=version, revision=revision,
                                        owner=owner, recipe=recipe)
                        for receipt in installer_receipts)
    elif installer_receipts:
        raise ValueError('Online installers require their original common bootstrap receipt')
    if native_path is not None and native_path not in payloads:
        # Reusing an installer needs its original public bytes. A new one must
        # pass the typed producer path above before its recipe can be exposed.
        confirmed(native_path, native_tag, required=True)
    paths = payloads + recipes
    if len({p.name for p in paths}) != len(paths):
        raise ValueError('Consumer publication selects duplicate asset names')
    originals = {path: (path.stat().st_size, sha(path)) for path in paths}
    def unchanged(path):
        if path.is_symlink() or (path.stat().st_size, sha(path)) != originals[path]:
            raise ValueError('Selected consumer original changed during publication')
    for path in paths:
        confirmed(path, tag)  # Every existing conflict is checked before effects.
        unchanged(path)
    uploaded = []
    for group in (payloads, recipes):
        for path in group:
            unchanged(path)
            if path.name not in existing:
                owner.run('gh', 'release', 'upload', tag, str(path), '--repo', repository)
                uploaded.append(path.name)
        existing = inventory(tag, refresh=True)
        for path in group:
            confirmed(path, tag, required=True)
            unchanged(path)
    return {'published': True, 'tag': tag, 'source': revision, 'assets': [p.name for p in paths],
            'uploaded': uploaded, 'existingAssetsUnchanged': True, 'advertised': False,
            'channelPromoted': False, 'installerQualified': False}


BRIDGE = availability.BRIDGE


def bridge_asset(root, dist, version, revision):
    """Only a complete ordinary release can introduce the independent reader."""
    from consumer_release_handoff import delivery_policy
    targets, independent = delivery_policy(root)
    if independent or not targets:
        return []
    receipt = load(dist / 'complete-hosts.json')  # Already verified by complete_host_assets.
    present = {row['target'] for row in receipt['hosts']}
    if not targets.issubset(present):
        raise ValueError('Compatibility bridge must contain every required platform')
    value = {'schemaVersion': 1, 'kind': 'independent-platform-bridge', 'version': version,
             'source': revision, 'targets': sorted(present)}
    return [write_record(dist / BRIDGE, value)]


def require_bridge(root, repository, version, *, owner):
    """Check the complete legacy latest before any independent publication effect."""
    latest = json.loads(owner.run('gh', 'api', f'repos/{repository}/releases/latest'))
    if latest.get('immutable') is True:
        raise ValueError('GitHub has locked the compatibility bridge; availability cannot be appended')
    tag = latest.get('tag_name', '')
    if (not re.fullmatch(r'v\d+\.\d+\.\d+', tag) or latest.get('draft') is not False
            or latest.get('prerelease') is not False
            or tuple(map(int, tag[1:].split('.'))) >= tuple(map(int, version.split('.')))):
        raise ValueError('Independent delivery requires an earlier complete compatibility bridge')
    assets = catalog_assets(repository, latest.get('id'), owner=owner)
    names = [a['name'] for a in assets]
    if names.count(BRIDGE) != 1 or not 0 < next(a['size'] for a in assets if a['name'] == BRIDGE) <= 65536:
        raise ValueError('Publish the complete reader-capable bridge before independent delivery')
    with tempfile.TemporaryDirectory(prefix='platform-bridge-') as temporary:
        owner.run('gh', 'release', 'download', tag, '--repo', repository, '--pattern', BRIDGE, '--dir', temporary)
        bridge_path = Path(temporary) / BRIDGE
        matching_asset(repository, tag, bridge_path, next(a for a in assets if a['name'] == BRIDGE), owner=owner)
        record = load(bridge_path)
    targets = record.get('targets')
    if (record.get('schemaVersion') != 1 or record.get('kind') != 'independent-platform-bridge'
            or record.get('version') != tag[1:] or not isinstance(record.get('source'), str)
            or not re.fullmatch('[a-f0-9]{40}', record['source']) or not isinstance(targets, list) or not targets
            or any(not isinstance(t, str) or t not in availability.TARGETS for t in targets)
            or len(targets) != len(set(targets))):
        raise ValueError('Compatibility bridge has an invalid original platform selection')
    remote = owner.run('git', 'ls-remote', 'origin', 'refs/tags/' + tag, 'refs/tags/' + tag + '^{}', cwd=root)
    rows = [r.split() for r in remote.splitlines()]
    resolved = next((r[0] for r in rows if len(r) == 2 and r[1].endswith('^{}')),
                    rows[0][0] if len(rows) == 1 and len(rows[0]) == 2 else None)
    if resolved != record['source']:
        raise ValueError('Compatibility bridge differs from its immutable tag')
    required = ['SHA256SUMS', f'amplifier_unified-{tag[1:]}-py3-none-any.whl',
                f'amplifier_unified-{tag[1:]}.tar.gz']
    # The bridge stays complete for its own original platforms. New targets
    # arrive through separately qualified delivery records and advertisements.
    required += [f'amplifier-unified-{tag[1:]}-{target}.{suffix}'
                 for target in targets for suffix in ('zip', 'manifest.json')]
    if any(names.count(name) != 1 for name in required):
        raise ValueError('The compatibility bridge no longer has all original platform assets')
    return {**record, 'releaseId': latest['id'], 'assets': assets}


def catalog_assets(repository, release_id, *, owner):
    if type(release_id) is not int or release_id <= 0:
        raise ValueError('Compatibility bridge has no exact release identity')
    result = []
    for page in range(1, 11):
        suffix = '' if page == 1 else f'&page={page}'
        values = json.loads(owner.run('gh', 'api',
            f'repos/{repository}/releases/{release_id}/assets?per_page=100' + suffix))
        if (not isinstance(values, list) or len(values) > 100
                or any(not isinstance(a, dict) or not isinstance(a.get('name'), str) for a in values)):
            raise ValueError('Invalid compatibility bridge asset inventory')
        result.extend(values)
        if len(values) < 100:
            names = [a['name'] for a in result]
            if len(names) != len(set(names)):
                raise ValueError('Ambiguous compatibility bridge assets')
            return result
    raise ValueError('Compatibility bridge catalogue is full; publish a new complete bridge')


def advertisements(dist, version, revision, bridge, paths):
    result = []
    for path in paths:
        if path.name == availability.APPLICATION:
            target = 'application'
        elif path.name.endswith('.delivery.json'):
            target = load(path)['hosts'][0]['target']
        else:
            continue
        value = {'schemaVersion': 1, 'kind': 'release-availability', 'version': version,
                 'source': revision, 'target': target,
                 'bridge': {key: bridge[key] for key in ('version', 'source')},
                 'record': {'name': path.name, 'sha256': sha(path)}}
        availability.advertisement(value, version, revision, target, bridge)
        result.append(write_record(dist / availability.advertisement_name(version, target), value))
    return result


def matching_asset(repository, tag, path, item, *, owner):
    if item.get('size') != path.stat().st_size:
        raise ValueError('Existing catalogue asset differs from original bytes')
    digest = item.get('digest')
    if digest is None:
        with tempfile.TemporaryDirectory(prefix='availability-readback-') as temporary:
            owner.run('gh', 'release', 'download', tag, '--repo', repository,
                      '--pattern', path.name, '--dir', temporary)
            digest = 'sha256:' + sha(Path(temporary) / path.name)
    if digest != 'sha256:' + sha(path):
        raise ValueError('Existing catalogue asset differs from original bytes')


def check_advertisements(repository, bridge, paths, *, owner):
    existing = {a['name']: a for a in bridge['assets']}
    missing = [p for p in paths if p.name not in existing]
    # The reader must see a terminal short page, including after these uploads.
    if len(existing) + len(missing) >= 1000:
        raise ValueError('Compatibility bridge catalogue capacity requires a new complete bridge')
    for path in paths:
        if path.name in existing:
            matching_asset(repository, 'v' + bridge['version'], path, existing[path.name], owner=owner)


def advertise(root, repository, tag, revision, dist, *, owner, paths,
              published_facts=None, append_readiness=False):
    """Advertise only confirmed public bytes, with readiness uploaded first.

    Composed delivery has already hashed and natively tested the large public
    packages. Its admitted facts let this last step verify GitHub's digests
    without fetching those packages again. The ordinary original-producer path
    continues to verify its local files exactly as before.
    """
    bridge = require_bridge(root, repository, tag[1:], owner=owner)
    ads = advertisements(dist, tag[1:], revision, bridge, paths)
    check_advertisements(repository, bridge, ads, owner=owner)
    published = json.loads(owner.run('gh', 'api', f'repos/{repository}/releases/tags/{tag}'))
    if published.get('tag_name') != tag or published.get('draft') is not False or published.get('prerelease') is not False:
        raise ValueError('Only a confirmed public release can be advertised')
    assets = published.get('assets', [])
    names = [a.get('name') for a in assets]
    if len(names) != len(set(names)):
        raise ValueError('Ambiguous final published asset inventory')
    expanded = list(paths)
    for path in paths:
        if path.name == availability.APPLICATION:
            expanded += [dist / name for name in load(path)['assets']]
    pending = []
    for path in expanded:
        if path.name not in names:
            if append_readiness and path in paths and path.name.endswith('.delivery.json'):
                record = load(path)
                target = record.get('hosts', [{}])[0].get('target')
                availability.platform(record, tag[1:], revision, target, record.get('applicationWheelSha256'))
                if path.name != availability.platform_name(tag[1:], target):
                    raise ValueError('Noncanonical composed readiness name')
                pending.append(path)
                continue
            raise ValueError('Publication is incomplete; availability remains pending')
        item = assets[names.index(path.name)]
        fact = (published_facts or {}).get(path.name)
        if fact is None:
            matching_asset(repository, tag, path, item, owner=owner)
        elif (item.get('size') != fact['size'] or item.get('digest') != 'sha256:' + fact['sha256']
              or item.get('state') != 'uploaded' or item.get('browser_download_url') != fact['url']):
            raise ValueError('Public composed package differs from its admitted native evidence')
    # Refuse every conflicting package/readiness/advertisement before the first
    # write. A lost upload response leaves an immutable record for safe reentry.
    for path in pending:
        owner.run('gh', 'release', 'upload', tag, str(path), '--repo', repository)
    if pending:
        current = catalog_assets(repository, published['id'], owner=owner)
        for path in pending:
            matches = [item for item in current if item['name'] == path.name]
            if len(matches) != 1:
                raise ValueError('Readiness upload outcome is uncertain; inspect before retry')
            matching_asset(repository, tag, path, matches[0], owner=owner)
    # All final platform files were observed before advertising any of them.
    existing = {a['name']: a for a in bridge['assets']}
    for path in ads:
        if path.name not in existing:
            owner.run('gh', 'release', 'upload', 'v' + bridge['version'], str(path), '--repo', repository)
    observed = {a['name']: a for a in catalog_assets(repository, bridge['releaseId'], owner=owner)}
    for path in ads:
        if path.name not in observed:
            raise ValueError('Availability upload outcome is uncertain; inspect before retry')
        matching_asset(repository, 'v' + bridge['version'], path, observed[path.name], owner=owner)
    # Only after every new advertisement is confirmed public.
    return prune_advertisements(repository, bridge, list(observed.values()), owner=owner)


# A reader selects only the highest advertised version for its own target
# (consumer_updates.available_release). An automatic check can take that entry
# from a listing that it saved a whole check interval ago, 24 hours at most
# (updates.CHECK_INTERVAL_HOURS), and then downloads the entry by its name. A
# missing entry fails every automatic check until the saved listing expires.
# So a replaced entry stays for that interval, and for the same time again as
# a margin: a reader whose clock was set back keeps a saved listing for longer.
# Keep the newest entry of each target regardless of age. Older entries stay
# for the time window above, however many releases occur within it.
RETAINED_ADVERTISEMENTS = 1
LISTING_REUSE_HOURS = 24
REPLACEMENT_MARGIN_HOURS = 24


def upload_time(asset):
    """GitHub's time of the complete upload, or None when the listing has none."""
    try:
        return datetime.strptime(asset['updated_at'], '%Y-%m-%dT%H:%M:%SZ')
    except (KeyError, TypeError, ValueError):
        return None


def superseded_advertisements(assets, keep=RETAINED_ADVERTISEMENTS):
    """Advertisement names that no reader can still select, for each target.

    The newest `keep` versions of every target stay, also a target whose newest
    version is old. An older entry stays while a saved listing can still name
    it as the newest: for LISTING_REUSE_HOURS plus REPLACEMENT_MARGIN_HOURS
    after the first upload of any newer version of its target. Uploads can
    arrive out of version order, so that is the earliest newer upload, not the
    next version's. All times are GitHub's: the upload times in this listing,
    measured against its newest advertisement, which the publisher has just
    confirmed. A target with an entry that has no usable time keeps everything.
    A name that is not an advertisement is never returned.
    """
    if type(keep) is not int or keep < 1:
        raise ValueError('At least the newest advertisement of each target stays')
    targets = {}
    for asset in assets:
        match = availability.ADVERTISEMENT.fullmatch(asset['name'])
        if match:
            targets.setdefault(match[2], []).append(
                (tuple(map(int, match[1].split('.'))), asset['name'], upload_time(asset)))
    times = [time for rows in targets.values() for _, _, time in rows if time is not None]
    if not times:
        return []
    limit = max(times) - timedelta(hours=LISTING_REUSE_HOURS + REPLACEMENT_MARGIN_HOURS)
    result = []
    for rows in targets.values():
        if any(time is None for _, _, time in rows):
            continue
        rows.sort()
        replaced = None  # The earliest upload of a newer version of this target.
        for index in range(len(rows) - 1, -1, -1):
            _, name, time = rows[index]
            if index < len(rows) - keep and replaced <= limit:
                result.append(name)
            replaced = time if replaced is None else min(replaced, time)
    return sorted(result)


def prune_advertisements(repository, bridge, assets, *, owner, keep=RETAINED_ADVERTISEMENTS):
    """Remove superseded advertisements so the bounded catalogue does not fill.

    Only entries that no saved listing can still name as the newest go: see
    superseded_advertisements. An advertisement is a discovery entry. The
    immutable records are the delivery files on each version release, and this
    never touches them or an original bridge asset. A removal that fails leaves
    a harmless extra entry: report it and go on, because the release is already
    public and advertised. The capacity check before publication still stops a
    catalogue that fills.
    """
    removed = []
    for name in superseded_advertisements(assets, keep):
        try:
            owner.run('gh', 'release', 'delete-asset', 'v' + bridge['version'], name,
                      '--repo', repository, '--yes')
        except Exception as error:  # Housekeeping must not fail a confirmed publication.
            print(f'Superseded availability advertisement was not removed: {name} ({type(error).__name__})',
                  file=sys.stderr)
        else:
            removed.append(name)
    return removed
