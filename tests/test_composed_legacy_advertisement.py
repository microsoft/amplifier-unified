"""Original native evidence admits composed bytes to the unchanged old reader."""
import copy
from functools import partial
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import zipfile

import pytest

from amplifier_web import consumer_bundles as bundles, consumer_composition as composition
from amplifier_web import release_availability as availability, release_channels as channels
from scripts import package_consumer_composition as producer, release_delivery as delivery
from scripts.package_consumer_archive import seal
from test_consumer_composition import application, asset, complete_host
from test_release_automation import release
import platform_release as platform


def test_standalone_advertiser_uses_tooling_imports_from_another_checkout(tmp_path):
    result = subprocess.run([sys.executable, '-I', '-S', release.__file__,
        'advertise-composed', '--repository', 'untrusted/example', '--tag', 'v1.1.0',
        '--revision', 'b' * 40, '--dist', str(tmp_path / 'evidence'),
        '--delivery', str(tmp_path / 'delivery.json')], cwd=tmp_path,
        capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
    assert 'Composed advertisement requires the exact published source' in result.stderr
    assert 'ModuleNotFoundError' not in result.stderr


def encoded(value):
    return (json.dumps(value, indent=2) + '\n').encode()


@pytest.fixture
def composed(tmp_path, monkeypatch, request):
    version, source, tag = '1.1.0', 'b' * 40, 'v1.1.0'
    targets = sorted(availability.TARGETS)
    root, old, current, dist = (tmp_path / name for name in ('source', 'old', 'current', 'evidence'))
    for path in (root, old, current):
        path.mkdir()
    (root / 'amplifier_web').mkdir()
    (root / 'amplifier_web/consumer_composition.py').write_text('# selected owner\n')
    (root / 'pyproject.toml').write_text('[tool.amplifier.release]\nnative_delivery=true\n'
        'independent_platforms=true\nnative_targets=' + json.dumps(targets) + '\n')
    public, originals, documents, jobs, artifact_rows, calls = {'v1.0.0': {}, tag: {}}, {}, {}, [], [], []
    tooling_source = [source]
    def publish_file(path, selected_tag):
        public[selected_tag][path.name] = path.read_bytes()
        return asset(path, tag=selected_tag)
    def facts(selected_tag):
        return [{'name': name, 'size': len(raw), 'digest': 'sha256:' + delivery.digest(raw),
                 'state': 'uploaded', 'browser_download_url': composition.RELEASE_URL + selected_tag + '/' + name}
                for name, raw in public[selected_tag].items()]
    old_app, old_descriptor = application(old)
    new_app, new_descriptor = application(current, version=version, revision=source)
    common = current / f'amplifier-application-{version}.zip'
    new_app.rename(common)
    sdist = current / f'amplifier_unified-{version}.tar.gz'
    sdist.write_bytes(b'fixture source archive; no execution')
    app_inputs = {'application': publish_file(common, tag),
                  'wheel': publish_file(current / new_descriptor['wheel']['filename'], tag),
                  'sdist': publish_file(sdist, tag)}
    app_record = {'schemaVersion': 1, 'kind': 'independent-application', 'version': version,
                  'source': source, 'assets': {value['url'].rsplit('/', 1)[1]: value['sha256']
                    for key, value in app_inputs.items() if key in {'wheel', 'sdist'}}}
    public[tag][availability.APPLICATION] = encoded(app_record)
    plan = {'schemaVersion': 1, 'kind': 'hosted-application-delivery', 'publicationStatus': 'published',
            'publisher': {'id': 100, 'attempt': 1}, 'version': version, 'revision': source, 'tag': tag,
            'runtimePolicy': 'retain-compatible-recommended', 'sequence': 6, 'application': app_inputs,
            'targets': {}, 'catalogBefore': {'commit': 'c' * 40, 'sha256': 'd' * 64,
                'catalog': {'schemaVersion': 1, 'kind': 'amplifier-release-channels',
                            'channels': {name: {} for name in channels.CHANNELS}}}}
    native_mode = getattr(request, 'param', None) == 'native-candidates'
    if native_mode:
        plan['runtimePolicy'] = 'selected-native-candidates'
    listing = copy.deepcopy(plan['catalogBefore']['catalog'])
    selections = {}
    for index, target in enumerate(targets):
        host, _ = complete_host(old, old_app, old_descriptor, target)
        runtime = old / (f'amplifier-runtime-1.0.0-{target}.zip' if native_mode else ('runtime-' + target + '.zip'))
        runtime_manifest = composition.package_runtime(host, old_app, runtime,
            expected_manifest_sha256=bundles.manifest_digest(host), target=target)
        runtime_asset = publish_file(runtime, tag if native_mode else 'v1.0.0')
        closure = runtime_manifest['composition']['inputSha256']
        if native_mode:
            repo, workflow, artifact_name = delivery.NATIVE_PRODUCERS[target]
            plan['targets'][target] = {'nativeCandidate': {
                'repository': repo, 'workflow': workflow, 'runId': 9001, 'attempt': 1, 'headSha': 'd' * 40,
                'artifact': {'id': 5001, 'name': artifact_name, 'size': 123456, 'sha256': 'c' * 64}}}
        else:
            origin_receipt = producer.release(old_app, runtime, old / ('origin-' + target),
                application_url=asset(old_app)['url'], runtime_url=runtime_asset['url'],
                manifest_url=composition.RELEASE_URL + 'v1.0.0/manifest-' + target + '.json',
                runtime_input_sha256=closure, sequence=5)
            origin_recipe = json.loads(Path(origin_receipt['recipe']['path']).read_bytes())
            plan['targets'][target] = {'origin': {'recipe': origin_recipe,
                'artifact': asset(Path(origin_receipt['recipe']['path']))}, 'runtimeInputSha256': closure}
        stem = f'amplifier-unified-{version}-{target}'
        receipt = producer.release(common, runtime, current / target,
            application_url=app_inputs['application']['url'], runtime_url=runtime_asset['url'],
            manifest_url=composition.RELEASE_URL + tag + '/' + stem + '.manifest.json',
            runtime_input_sha256=closure, sequence=6)
        recipe_path, manifest_path = (Path(receipt[key]['path']) for key in ('recipe', 'manifest'))
        recipe = json.loads(recipe_path.read_bytes())
        recipe_asset = publish_file(recipe_path, tag)
        publish_file(manifest_path, tag)
        payload = current / ('payload-' + target)
        composition.compose(common, runtime, manifest_path, payload, recipe=recipe)
        archived = seal(payload, current / ('sealed-' + target),
                        expected_sha256=recipe['manifest']['sha256'], target=target)
        archive_asset = publish_file(Path(archived['archive']), tag)
        archived.update(archive=stem + '.zip', manifest=stem + '.manifest.json')
        smoke = {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'passed',
            'recipe': recipe_asset, 'recipeSha256': recipe_asset['sha256'],
            **{key: recipe[key] for key in ('version', 'revision', 'target', 'sequence')},
            'temporaryFilesRemoved': True, 'checks': {name: True for name in
                ('publicBytes', 'completeInventory', 'nativeImports', 'workerImports', 'payloadUnchanged')}}
        target_row = {'schemaVersion': 1, 'kind': 'hosted-application-target', 'status': 'passed',
            'phase': 'complete', 'publisher': plan['publisher'], 'version': version, 'revision': source,
            'sequence': 6, 'target': target, 'workflowRun': 200, 'workflowAttempt': 1,
            'toolRevision': source,
            'recipe': recipe_asset, 'archive': archive_asset, 'smoke': smoke}
        documents[target] = {'target.json': target_row, 'composition.json': receipt, 'archive.json': archived,
            'recipe.json': recipe, 'manifest.json': json.loads(manifest_path.read_bytes()), 'smoke.json': smoke,
            'publication.json': {'published': True, 'tag': tag, 'source': source,
                'existingAssetsUnchanged': True, 'assets': [stem + '.zip', stem + '.manifest.json', recipe_path.name]}}
        # Preserve exact canonical bytes; the original producer's encoding is part of each digest.
        documents[target]['recipe.json'] = recipe_path.read_bytes()
        documents[target]['manifest.json'] = manifest_path.read_bytes()
        selections[target] = {'artifact': recipe_asset, 'recipe': recipe, 'archive': archive_asset,
                              'smoke': smoke, 'workflowAttempt': 1, 'toolRevision': source}
        for entries in listing['channels'].values():
            entries[target] = recipe_asset
        jobs.append({'id': 1000 + index, 'name': f'deliver ({target})', 'run_id': 200,
                     'head_sha': source, 'run_attempt': 1, 'status': 'completed', 'conclusion': 'success'})
    if getattr(request, 'param', None) == 'large-plan':
        verified = [{'artifact': row['origin']['artifact'], 'sequence': 5}
                    for row in plan['targets'].values()] * 100
        plan['publishedSequences'] = {'maximum': 5, 'recipeCount': len(verified),
            'inventorySha256': delivery.digest(delivery.encoded(verified)), 'verified': verified}
    plan_raw = delivery.encoded(plan)
    if getattr(request, 'param', None) == 'large-plan':
        assert channels.MAX_METADATA < len(plan_raw) < delivery.MAX_PLAN_BYTES
    public[tag][delivery.PLAN] = plan_raw
    plan_sha = delivery.digest(plan_raw)
    for index, target in enumerate(targets):
        documents[target]['target.json']['planSha256'] = plan_sha
        transport = io.BytesIO()
        with zipfile.ZipFile(transport, 'w') as package:
            for name, value in documents[target].items():
                package.writestr(name, value if isinstance(value, bytes) else encoded(value))
        raw = originals[300 + index] = transport.getvalue()
        artifact_rows.append({'id': 300 + index, 'name': f'release-delivery-200-{target}-1',
            'expired': False, 'size_in_bytes': len(raw), 'digest': 'sha256:' + delivery.digest(raw),
            'workflow_run': {'id': 200, 'head_sha': source}})
    catalog_raw = delivery.encoded(listing)
    result = {'schemaVersion': 1, 'kind': 'hosted-application-delivery-result', 'status': 'channels-promoted',
        'publisher': plan['publisher'], 'delivery': {'id': 200, 'attempt': 1, 'revision': source},
        'version': version, 'revision': source, 'tag': tag, 'sequence': 6, 'planSha256': plan_sha,
        'publicReadback': {'catalog': listing, 'sha256': delivery.digest(catalog_raw)}, 'targets': selections}
    result_path = tmp_path / 'delivery.json'
    def save():
        result_path.write_bytes(encoded(result))
    save()
    publisher_run = {'id': 100, 'run_attempt': 1, 'head_sha': source, 'head_branch': 'main',
        'path': '.github/workflows/release.yml', 'status': 'completed', 'conclusion': 'success',
        'repository': {'full_name': delivery.REPOSITORY}, 'head_repository': {'full_name': delivery.REPOSITORY}}
    native_run = {**publisher_run, 'id': 200, 'path': '.github/workflows/release-delivery.yml',
                  'status': 'in_progress', 'conclusion': None, 'event': 'workflow_run'}
    publisher_jobs = [{'name': 'release', 'run_id': 100, 'head_sha': source, 'run_attempt': 1, 'conclusion': 'success'}]
    def api(*args):
        endpoint = args[-1]
        if endpoint.endswith('/runs/100/attempts/1'):
            return publisher_run
        if endpoint.endswith(('/runs/200', '/runs/201')):
            return native_run
        if '/runs/100/jobs?' in endpoint:
            return [{'jobs': publisher_jobs}]
        if any(f'/runs/{identity}/jobs?' in endpoint for identity in (200, 201)):
            return [{'jobs': jobs}]
        if any(f'/runs/{identity}/artifacts?' in endpoint for identity in (200, 201)):
            return [{'artifacts': artifact_rows}]
        pytest.fail('Unexpected original evidence read: ' + endpoint)
    def read(url, **kwargs):
        if url == channels.CATALOG_URL:
            return catalog_raw
        selected_tag, name = url[len(composition.RELEASE_URL):].split('/')
        return public[selected_tag][name]
    original_read_asset = delivery.read_asset
    monkeypatch.setattr(delivery, 'read_asset', lambda item, **kwargs: original_read_asset(item, read=read, **kwargs))
    monkeypatch.setattr(delivery, 'inventory', lambda selected_tag: {row['name']: row for row in facts(selected_tag)})
    monkeypatch.setattr(channels, 'read_public', read)
    monkeypatch.setattr(delivery.checks, 'gh', api)
    monkeypatch.setattr(release, 'version_at', lambda _: version)
    bridge = {'schemaVersion': 1, 'kind': 'independent-platform-bridge', 'version': '1.0.0',
              'source': 'a' * 40, 'targets': targets, 'releaseId': 10, 'assets': []}
    old_public = {}
    monkeypatch.setattr(platform, 'require_bridge', lambda *a, **k: {**bridge, 'assets': [
        {'name': name, 'size': len(raw), 'digest': 'sha256:' + delivery.digest(raw)} for name, raw in old_public.items()]})
    fail_after = [None]
    def run(*args, **kwargs):
        calls.append(args)
        if args[:3] == ('git', 'rev-parse', 'HEAD'):
            return source if kwargs.get('cwd') == root else tooling_source[0]
        if args[:2] == ('git', 'ls-remote'):
            return source + '\trefs/tags/' + tag
        if args[:2] == ('gh', 'api'):
            if '/releases/tags/' in args[2]:
                return json.dumps({'id': 20, 'tag_name': tag, 'draft': False, 'prerelease': False, 'assets': facts(tag)})
            if '/releases/20/assets?' in args[2]:
                return json.dumps(facts(tag))
            if '/releases/10/assets?' in args[2]:
                return json.dumps([{'name': name, 'size': len(raw), 'digest': 'sha256:' + delivery.digest(raw)}
                                   for name, raw in old_public.items()])
        if args[:3] == ('gh', 'release', 'upload'):
            path = Path(args[4])
            destination = public[tag] if args[3] == tag else old_public
            assert path.name not in destination and '--clobber' not in args
            destination[path.name] = path.read_bytes()
            if fail_after[0] == path.name:
                raise RuntimeError('Lost original upload response')
            return ''
        pytest.fail('Unexpected public operation: ' + str(args))
    monkeypatch.setattr(release, 'run', run)
    downloads = []
    def download(args, *, stdout, check, timeout):
        identity = int(args[-1].split('/')[-2])
        downloads.append(identity)
        stdout.write(originals[identity])
    monkeypatch.setattr(release, 'subprocess', SimpleNamespace(run=download))
    return SimpleNamespace(root=root, dist=dist, path=result_path, record=result, save=save,
        public=public, old_public=old_public, source=source, tag=tag, targets=targets, plan=plan,
        jobs=jobs, artifact_rows=artifact_rows, originals=originals, downloads=downloads,
        publisher_run=publisher_run, native_run=native_run, calls=calls, fail_after=fail_after,
        documents=documents, tooling_source=tooling_source)


def advertise(c):
    return release.advertise_composed(c.root, delivery.REPOSITORY, c.tag, c.source, c.dist, c.path)


def fake_propagation(monkeypatch, stale_reads):
    """Serve a pre-promotion catalog for the first reads; return the sleeps taken."""
    current_read, clock, sleeps, remaining = channels.read_public, [0], [], [stale_reads]
    stale = channels.catalog(channels.decode(current_read(channels.CATALOG_URL)))
    stale['channels']['recommended'] = {}

    def read(url, **kwargs):
        if url == channels.CATALOG_URL and remaining[0]:
            remaining[0] -= 1
            return delivery.encoded(stale)
        return current_read(url, **kwargs)

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds

    monkeypatch.setattr(channels, 'read_public', read)
    monkeypatch.setattr(delivery, 'public_readback',
        partial(delivery.public_readback, sleep=sleep, clock=lambda: clock[0]))
    return sleeps


@pytest.mark.parametrize('stale_reads', [0, 3])
def test_advertisement_waits_out_a_stale_public_catalog(composed, monkeypatch, stale_reads):
    sleeps = fake_propagation(monkeypatch, stale_reads)
    assert advertise(composed)['advertised'] is True
    assert sleeps == [3] * stale_reads


def test_advertisement_refuses_when_the_public_catalog_stays_stale(composed, monkeypatch):
    sleeps = fake_propagation(monkeypatch, -1)
    with pytest.raises(ValueError, match='stayed stale or different through the propagation wait'):
        advertise(composed)
    assert sum(sleeps) == 360  # Longer than the public URL's five-minute cache.
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in composed.calls)


def later_original(c):
    """A new main dispatch uses maintained tools with the unchanged public plan."""
    tools = 'e' * 40
    c.tooling_source[0] = tools
    c.record['delivery'].update(id=201, revision=tools)
    c.native_run.update(id=201, head_sha=tools, event='workflow_dispatch')
    for index, target in enumerate(c.targets):
        c.jobs[index].update(run_id=201, head_sha=tools)
        c.record['targets'][target]['toolRevision'] = tools
        c.documents[target]['target.json'].update(workflowRun=201, toolRevision=tools)
        transport = io.BytesIO()
        with zipfile.ZipFile(transport, 'w') as package:
            for name, value in c.documents[target].items():
                package.writestr(name, value if isinstance(value, bytes) else encoded(value))
        raw = c.originals[400 + index] = transport.getvalue()
        c.artifact_rows[index].update(id=400 + index, name=f'release-delivery-201-{target}-1',
            size_in_bytes=len(raw), digest='sha256:' + delivery.digest(raw),
            workflow_run={'id': 201, 'head_sha': tools})
    c.save()


def test_later_accepted_main_tools_recover_exact_old_source_without_restamping_readiness(composed):
    c = composed
    advertise(c)
    public_before = dict(c.public[c.tag]), dict(c.old_public)
    later_original(c)
    c.calls.clear()
    result = advertise(c)
    assert result['source'] == c.source
    assert all(row['runId'] == 201 and row['toolRevision'] == 'e' * 40
               for row in result['nativeEvidence'].values())
    assert public_before == (c.public[c.tag], c.old_public)
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in c.calls)


@pytest.mark.parametrize('damage', ['branch', 'repository', 'executing-tools', 'claimed-tools'])
def test_tooling_recovery_requires_the_exact_canonical_main_execution(composed, damage):
    c = composed
    later_original(c)
    if damage == 'branch':
        c.native_run['head_branch'] = 'arbitrary-fix'
    elif damage == 'repository':
        c.native_run['head_repository'] = {'full_name': 'other/amplifier-unified'}
    elif damage == 'executing-tools':
        c.tooling_source[0] = 'f' * 40
    else:
        c.record['targets'][c.targets[-1]]['toolRevision'] = c.source
    c.save()
    with pytest.raises(ValueError):
        advertise(c)
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in c.calls)


@pytest.mark.parametrize('composed', ['small-plan', 'large-plan', 'native-candidates'], indirect=True)
def test_original_composed_native_results_publish_readiness_then_advertisements_and_reenter(composed):
    c = composed
    before = dict(c.public[c.tag])
    result = advertise(c)
    assert result['advertised'] and result['provenance'] == 'hosted-composition'
    uploads = [row for row in c.calls if row[:3] == ('gh', 'release', 'upload')]
    assert len(uploads) == 13
    assert all(row[3] == c.tag for row in uploads[:6])
    assert all(row[3] == 'v1.0.0' for row in uploads[6:])
    assert all(c.public[c.tag][name] == raw for name, raw in before.items())
    for target in c.targets:
        ready = json.loads(c.public[c.tag][availability.platform_name('1.1.0', target)])
        assert 'nativeDelivery' not in ready and ready['composedDelivery']['scope'] == 'public-composed-package'
        selected = availability.platform(ready, '1.1.0', c.source, target, ready['applicationWheelSha256'])
        assert selected['sha256'] == c.record['targets'][target]['archive']['sha256']
        assert result['nativeEvidence'][target]['runId'] == 200
        assert result['nativeEvidence'][target]['attempt'] == 1
    published = dict(c.public[c.tag]), dict(c.old_public)
    c.calls.clear()
    # Retrying the final job retains successful earlier native jobs/artifacts.
    c.native_run['run_attempt'] = c.record['delivery']['attempt'] = 2
    c.save()
    repeated = advertise(c)
    assert len(c.downloads) == 6
    assert repeated['nativeEvidence'] == result['nativeEvidence']
    assert published == (c.public[c.tag], c.old_public)
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in c.calls)


@pytest.mark.parametrize('damage', ['publisher-failed', 'publisher-source', 'native-failed', 'wrong-workflow', 'wrong-run',
    'incomplete', 'caller-smoke', 'latest-failed', 'missing-artifact', 'artifact-digest', 'artifact-run',
    'changed-archive', 'changed-runtime', 'changed-plan', 'changed-readiness', 'changed-advertisement'])
def test_any_unproved_or_conflicting_target_refuses_before_public_effects(composed, damage):
    c = composed
    target = c.targets[-1]  # Earlier validated targets must not already be advertised.
    chosen = c.record['targets'][target]
    if damage == 'publisher-failed':
        c.publisher_run['conclusion'] = 'failure'
    elif damage == 'publisher-source':
        c.publisher_run['head_sha'] = 'e' * 40
    elif damage == 'native-failed':
        c.native_run.update(status='completed', conclusion='failure')
    elif damage == 'wrong-workflow':
        c.native_run['path'] = '.github/workflows/untrusted.yml'
    elif damage == 'wrong-run':
        c.record['delivery']['id'] = 201
    elif damage == 'incomplete':
        del c.record['targets'][target]
    elif damage == 'caller-smoke':
        chosen['smoke']['checks']['nativeImports'] = False
    elif damage == 'latest-failed':
        c.native_run['run_attempt'] = c.record['delivery']['attempt'] = 2
        c.jobs.append({**c.jobs[-1], 'run_attempt': 2, 'conclusion': 'failure'})
    elif damage == 'missing-artifact':
        c.artifact_rows.pop()
    elif damage == 'artifact-digest':
        c.artifact_rows[-1]['digest'] = 'sha256:' + 'e' * 64
    elif damage == 'artifact-run':
        c.artifact_rows[-1]['workflow_run']['id'] = 201
    elif damage in {'changed-archive', 'changed-runtime'}:
        item = chosen['archive'] if damage == 'changed-archive' else chosen['recipe']['runtime']
        selected_tag, name = item['url'][len(composition.RELEASE_URL):].split('/')
        c.public[selected_tag][name] += b'changed'
    elif damage == 'changed-plan':
        c.public[c.tag][delivery.PLAN] += b' '
    elif damage == 'changed-readiness':
        c.public[c.tag][availability.platform_name('1.1.0', target)] = b'conflicting immutable readiness'
    else:
        c.old_public[availability.advertisement_name('1.1.0', target)] = b'conflicting old-reader advertisement'
    c.save()
    with pytest.raises(ValueError):
        advertise(c)
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in c.calls)


@pytest.mark.parametrize('phase', ['readiness', 'advertisement'])
def test_lost_upload_is_observed_without_replacing_or_repeating_it(composed, phase):
    c = composed
    name = (availability.platform_name('1.1.0', c.targets[0]) if phase == 'readiness'
            else availability.advertisement_name('1.1.0', 'application'))
    c.fail_after[0] = name
    with pytest.raises(RuntimeError, match='Lost original'):
        advertise(c)
    c.fail_after[0] = None
    c.calls.clear()
    advertise(c)
    assert not any(row[:3] == ('gh', 'release', 'upload') and Path(row[4]).name == name for row in c.calls)


def test_floor_reader_shapes_are_preserved_for_every_complete_composed_archive(composed, tmp_path):
    """The 0.137.5 reader selects these same fields, not producer provenance.

    That reader (83e4370) permits extra top-level manifest fields, consumes the
    schema-1 complete inventory/runtime descriptor and file-wheel provenance.
    Keep those shapes through the canonical seal/stage validators; do not strip
    composition or copy a historical implementation into another owner.
    """
    c = composed
    for target, selected in c.record['targets'].items():
        manifest = json.loads(c.public[c.tag][selected['recipe']['manifest']['url'].rsplit('/', 1)[1]])
        assert manifest['schema_version'] == 1
        assert set(manifest['runtime']) == {'schema_version', 'sources', 'profiles', 'local_roots'}
        assert manifest['runtime']['schema_version'] == 1
        assert manifest['runtime']['sources'] == 'runtime/sources.json'
        assert manifest['runtime']['local_roots'] == [composition.site_packages(target)]
        assert all(set(row) == {'path', 'sha256', 'size', 'mode'} for row in manifest['files'])
        archive = tmp_path / (target + '.zip')
        archive.write_bytes(c.public[c.tag][selected['archive']['url'].rsplit('/', 1)[1]])
        staged = tmp_path / ('legacy-' + target)
        bundles.stage_archive(archive, staged, target=target,
            expected_archive_sha256=selected['archive']['sha256'], expected_sha256=selected['recipe']['manifest']['sha256'])
        direct = json.loads((staged / composition.site_packages(target) /
                             'amplifier_unified-1.1.0.dist-info/direct_url.json').read_bytes())
        assert set(direct) == {'url', 'archive_info'} and direct['url'].startswith('file:')
        wheel = next(row for row in manifest['build_inputs']['wheels'] if row['name'] == 'amplifier-unified')
        assert direct['archive_info']['hashes']['sha256'] == wheel['sha256']
        # Extra composition metadata is preserved; altered selected bytes refuse.
        assert manifest['composition']['kind'] == 'amplifier-composed-payload'
        (staged / manifest['python']).write_bytes(b'changed')
        with pytest.raises(ValueError):
            bundles.validate_bundle(staged, expected_sha256=selected['recipe']['manifest']['sha256'], target=target)


def test_advertise_composed_supports_staged_recommended_promotion_when_experimental_moved_ahead(composed, monkeypatch):
    """Staged Recommended promotion succeeds on a newer main tooling SHA even when experimental moved ahead."""
    c = composed
    promo_sha = 'f' * 40
    c.tooling_source[0] = promo_sha
    c.native_run.update(status='completed', conclusion='success')
    promo_run = {
        'id': 301, 'run_attempt': 1, 'head_sha': promo_sha, 'head_branch': 'main',
        'path': delivery.STAGED_PROMOTION_WORKFLOW, 'status': 'in_progress', 'conclusion': None,
        'event': 'workflow_dispatch',
        'repository': {'full_name': delivery.REPOSITORY},
        'head_repository': {'full_name': delivery.REPOSITORY},
    }
    orig_api = delivery.checks.gh

    def staged_api(*args):
        if args[-1].endswith('/runs/301'):
            return promo_run
        return orig_api(*args)

    monkeypatch.setattr(delivery.checks, 'gh', staged_api)

    # Simulate experimental advancing to v1.2.0 while recommended selects v1.1.0,
    # AND stale record['publicReadback'] still reflecting an earlier experimental-only snapshot.
    live_listing = copy.deepcopy(c.record['publicReadback']['catalog'])
    live_listing['channels']['experimental'] = {}
    live_raw = delivery.encoded(live_listing)
    orig_read = channels.read_public

    def live_read(url, **kwargs):
        if url == channels.CATALOG_URL:
            return live_raw
        return orig_read(url, **kwargs)

    monkeypatch.setattr(channels, 'read_public', live_read)

    c.record['promotedChannels'] = ['recommended']
    c.record['promotion'] = {'id': 301, 'attempt': 1, 'revision': promo_sha}
    # Deliberately make record['publicReadback'] disagree with live experimental to verify recommended-only check.
    c.record['publicReadback'] = {'catalog': c.plan['catalogBefore']['catalog'], 'sha256': '0' * 64}
    c.save()

    result = advertise(c)
    assert result['advertised'] is True
    assert result['provenance'] == 'hosted-composition'
    assert result['targets'] == sorted(c.targets)

    # Untrusted staged promotion workflow must still fail closed.
    promo_run['path'] = '.github/workflows/untrusted.yml'
    with pytest.raises(ValueError, match='canonical promotion workflow'):
        advertise(c)
    promo_run['path'] = delivery.STAGED_PROMOTION_WORKFLOW

    # Live recommended NOT pointing to v1.1.0 must fail closed.
    bad_listing = copy.deepcopy(live_listing)
    del bad_listing['channels']['recommended'][c.targets[0]]
    live_raw = delivery.encoded(bad_listing)
    fake_propagation(monkeypatch, 0)
    with pytest.raises(ValueError, match='Recommended does not select'):
        advertise(c)
