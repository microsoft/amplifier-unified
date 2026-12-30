"""Hosted orchestration must preserve canonical package and publication owners."""
import base64
from collections import Counter
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
import zipfile

import pytest
import yaml

from scripts import release_delivery as delivery
from scripts import package_consumer_composition as producer
from test_consumer_composition import application, asset, complete_host


@pytest.fixture
def selected(tmp_path):
    old = tmp_path / 'old'
    old.mkdir()
    old_app, old_descriptor = application(old)
    current = tmp_path / 'new'
    current.mkdir()
    new_app, _ = application(current, version='1.1.0', revision='b' * 40)
    final_app = current / 'amplifier-application-1.1.0.zip'
    new_app.rename(final_app)
    sdist = current / 'amplifier_unified-1.1.0.tar.gz'
    sdist.write_bytes(b'fixture source; not an installed package')
    files = [final_app, current / 'amplifier_unified-1.1.0-py3-none-any.whl', sdist]
    assets = {path.name: {'name': path.name, 'state': 'uploaded', 'size': path.stat().st_size,
                        'digest': 'sha256:' + delivery.digest(path.read_bytes()),
                        'browser_download_url': delivery.composition.RELEASE_URL + 'v1.1.0/' + path.name}
              for path in files}
    listing = {'schemaVersion': 1, 'kind': 'amplifier-release-channels',
               'channels': {name: {} for name in delivery.channels.CHANNELS}}
    public = {row['browser_download_url']: path.read_bytes() for path, row in zip(files, assets.values())}
    runtime_paths = {}
    for target in ('linux-x86_64', 'linux-aarch64'):
        host, manifest = complete_host(old, old_app, old_descriptor, target)
        runtime = old / f'runtime-{target}.zip'
        delivery.composition.package_runtime(host, old_app, runtime,
            expected_manifest_sha256=delivery.digest((host / 'bundle.json').read_bytes()), target=target)
        _, descriptor = delivery.composition._read_runtime_manifest(runtime)
        folder = old / ('recipe-' + target)
        receipt = producer.release(old_app, runtime, folder,
            application_url=asset(old_app)['url'], runtime_url=asset(runtime)['url'],
            manifest_url=delivery.composition.RELEASE_URL + 'v1.0.0/manifest-' + target + '.json',
            runtime_input_sha256=descriptor['composition']['inputSha256'], sequence=5)
        for path in (old_app, runtime, Path(receipt['manifest']['path']), Path(receipt['recipe']['path'])):
            public[asset(path)['url']] = path.read_bytes()
        chosen = asset(Path(receipt['recipe']['path']))
        for entries in listing['channels'].values():
            entries[target] = chosen
        runtime_paths[target] = runtime
    raw = delivery.encoded(listing)
    snapshot = {'commit': 'c' * 40, 'sha256': delivery.digest(raw), 'catalog': listing}
    identity = {'publicationStatus': 'published', 'publisher': {'id': 100, 'attempt': 1},
                'version': '1.1.0', 'revision': 'b' * 40, 'tag': 'v1.1.0'}
    def read(url, **kwargs):
        return public[url]
    sequences = {'maximum': 5, 'recipeCount': 2, 'inventorySha256': 'd' * 64, 'verified': []}
    plan = delivery.make_plan(identity, snapshot, runtime_paths, assets, sequences=sequences, read=read)
    return SimpleNamespace(plan=plan, identity=identity, snapshot=snapshot, public=public, read=read,
                           assets=assets, application=final_app, runtimes=runtime_paths, sequences=sequences)


def new_selections(selected, tmp_path):
    rows = {}
    for target, inputs in selected.plan['targets'].items():
        folder = tmp_path / target
        receipt = producer.release(selected.application, selected.runtimes[target], folder,
            application_url=selected.plan['application']['application']['url'],
            runtime_url=inputs['origin']['recipe']['runtime']['url'],
            manifest_url=delivery.composition.RELEASE_URL + 'v1.1.0/manifest-' + target + '.json',
            runtime_input_sha256=inputs['runtimeInputSha256'], sequence=selected.plan['sequence'])
        recipe_path = Path(receipt['recipe']['path'])
        recipe = json.loads(recipe_path.read_bytes())
        chosen = asset(recipe_path, tag='v1.1.0')
        smoke = {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'passed',
                 'recipeSha256': chosen['sha256'], **{key: recipe[key] for key in ('version', 'revision', 'target')}}
        rows[target] = {'artifact': chosen, 'recipe': recipe, 'smoke': smoke}
    return rows


def test_plan_captures_all_targets_original_sources_and_one_sequence(selected):
    plan = selected.plan
    assert delivery.validate_plan(plan, selected=selected.identity, targets=selected.runtimes) == plan
    assert plan['sequence'] == 6
    assert plan['runtimePolicy'] == 'retain-compatible-recommended'
    assert plan['catalogBefore'] == selected.snapshot
    for target, row in plan['targets'].items():
        assert row['origin']['recipe']['target'] == target
        assert '/v1.0.0/' in row['origin']['recipe']['runtime']['url']
        assert '/v1.1.0/' in plan['application']['application']['url']


@pytest.mark.parametrize('changed', ['partial', 'newer', 'bytes', 'native', 'manifest', 'unplanned-recipe'])
def test_plan_refuses_incomplete_or_changed_public_inputs(selected, changed):
    snapshot, public, assets = copy.deepcopy(selected.snapshot), dict(selected.public), dict(selected.assets)
    target = 'linux-x86_64'
    chosen = snapshot['catalog']['channels']['recommended'][target]
    recipe = json.loads(public[chosen['url']])
    if changed == 'partial':
        del snapshot['catalog']['channels']['experimental'][target]
    elif changed == 'bytes':
        public[chosen['url']] += b'changed'
    elif changed in {'newer', 'native'}:
        if changed == 'newer':
            recipe['version'] = '1.2.0'
        else:
            from test_release_channels import linux_native_recipe
            recipe['native'] = linux_native_recipe()['native']
        raw = delivery.encoded(recipe)
        public[chosen['url']] = raw
        changed_artifact = {**chosen, 'sha256': delivery.digest(raw), 'size': len(raw)}
        for entries in snapshot['catalog']['channels'].values():
            entries[target] = changed_artifact
    elif changed == 'manifest':
        public[recipe['manifest']['url']] += b'changed'
    else:
        assets['amplifier-release-1.1.0-linux-x86_64-3.json'] = {}
    with pytest.raises(ValueError):
        delivery.make_plan(selected.identity, snapshot, selected.runtimes, assets,
                           sequences=selected.sequences, read=lambda url, **kwargs: public[url])


def test_unpublished_and_changed_publisher_never_recover_a_plan(selected):
    with pytest.raises(ValueError, match='actually published'):
        delivery.make_plan({**selected.identity, 'publicationStatus': 'not-published'},
                           selected.snapshot, selected.runtimes, selected.assets)
    with pytest.raises(ValueError, match='different publisher'):
        delivery.validate_plan(selected.plan, selected={**selected.identity, 'publisher': {'id': 101, 'attempt': 1}})
    with pytest.raises(ValueError, match='platform set'):
        delivery.validate_plan(selected.plan, targets={'linux-x86_64'})


def test_sequence_includes_unpromoted_recipes_from_older_releases(selected):
    target = 'linux-x86_64'
    recipe = copy.deepcopy(selected.plan['targets'][target]['origin']['recipe'])
    recipe['sequence'] = 93
    name = delivery.composition.recipe_name(recipe)
    raw = delivery.encoded(recipe)
    item = {'url': delivery.composition.RELEASE_URL + 'v1.0.0/' + name,
            'sha256': delivery.digest(raw), 'size': len(raw)}
    row = {'name': name, 'state': 'uploaded', 'digest': 'sha256:' + item['sha256'],
           'browser_download_url': item['url'], 'size': item['size']}
    def api(*args):
        return [{'tag_name': 'v1.0.0', 'draft': False, 'prerelease': False, 'assets': [row]}]
    proof = delivery.published_sequences(api=api, read=lambda url, **kwargs: raw)
    assert proof['maximum'] == 93 and proof['verified'] == [{'artifact': item, 'sequence': 93}]
    plan = delivery.make_plan(selected.identity, selected.snapshot, selected.runtimes,
                              selected.assets, sequences=proof, read=selected.read)
    assert plan['sequence'] == 94


def test_old_recipe_sequence_comes_from_verified_body_not_its_version(selected):
    recipe = copy.deepcopy(selected.plan['targets']['linux-x86_64']['origin']['recipe'])
    recipe.update(schemaVersion=1, sequence=105)
    name = delivery.composition.recipe_name(recipe)
    raw = delivery.encoded(recipe)
    row = {'name': name, 'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw),
           'browser_download_url': delivery.composition.RELEASE_URL + 'v1.0.0/' + name, 'size': len(raw)}
    proof = delivery.published_sequences(api=lambda *args: [{'tag_name': 'v1.0.0', 'assets': [row]}],
                                         read=lambda url, **kwargs: raw)
    assert proof['maximum'] == 105
    row['name'] = 'amplifier-release-1.0.0-linux-x86_64-106.json'
    with pytest.raises(ValueError, match='differs from its immutable name'):
        delivery.published_sequences(api=lambda *args: [{'tag_name': 'v1.0.0', 'assets': [row]}],
                                      read=lambda url, **kwargs: raw)


@pytest.mark.parametrize('target_count', [2, 6])
def test_fresh_plan_reads_each_selected_recipe_once(selected, tmp_path, monkeypatch, record_property, target_count):
    """Count public metadata requests through the actual fresh-plan owner."""
    from scripts import consumer_release_handoff
    targets = sorted(delivery.smoke_owner.RUNNERS)[:target_count]
    public = dict(selected.public)
    snapshot = copy.deepcopy(selected.snapshot)
    snapshot['catalog']['channels'] = {name: {} for name in delivery.channels.CHANNELS}
    original = selected.plan['targets']['linux-x86_64']['origin']['recipe']
    original_manifest = json.loads(public[original['manifest']['url']])
    rows, recipe_urls, manifest_urls = [], [], []
    for target in targets:
        # This case qualifies metadata planning, not the payloads of these targets.
        manifest = {**original_manifest, 'target': target}
        manifest_raw = delivery.encoded(manifest)
        manifest_url = delivery.composition.RELEASE_URL + f'v1.0.0/manifest-{target}.json'
        public[manifest_url] = manifest_raw
        recipe = {**original, 'target': target, 'manifest': {
            'url': manifest_url, 'sha256': delivery.digest(manifest_raw), 'size': len(manifest_raw)}}
        name = delivery.composition.recipe_name(recipe)
        raw = delivery.encoded(recipe)
        chosen = {'url': delivery.composition.RELEASE_URL + 'v1.0.0/' + name,
                  'sha256': delivery.digest(raw), 'size': len(raw)}
        public[chosen['url']] = raw
        rows.append({'name': name, 'state': 'uploaded', 'digest': 'sha256:' + chosen['sha256'],
                     'browser_download_url': chosen['url'], 'size': chosen['size']})
        for entries in snapshot['catalog']['channels'].values():
            entries[target] = chosen
        recipe_urls.append(chosen['url'])
        manifest_urls.append(manifest_url)
    snapshot['sha256'] = delivery.digest(delivery.encoded(snapshot['catalog']))
    reads, inventory_calls, uploaded = [], [], {}
    def read(url, **kwargs):
        reads.append(url)
        return public[url]
    def api(*args):
        inventory_calls.append(args)
        return [{'tag_name': 'v1.0.0', 'draft': False, 'prerelease': False, 'assets': rows}]
    original_sequences, original_make, original_read = delivery.published_sequences, delivery.make_plan, delivery.read_asset
    monkeypatch.setattr(delivery, 'published_sequences', lambda **kwargs: original_sequences(api=api, read=read, **kwargs))
    monkeypatch.setattr(delivery, 'make_plan', lambda *args, **kwargs: original_make(*args, read=read, **kwargs))
    monkeypatch.setattr(delivery, 'read_asset', lambda item, **kwargs: original_read(item, **{**kwargs, 'read': read}))
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {**selected.assets, **uploaded})
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: copy.deepcopy(snapshot))
    monkeypatch.setattr(delivery, 'git_head', lambda root: selected.identity['revision'])
    monkeypatch.setattr(delivery, 'trusted_tools', lambda: 'e' * 40)
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: (set(targets), True))
    def upload(command, **kwargs):
        raw = Path(command[4]).read_bytes()
        url = delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN
        public[url] = raw
        uploaded[delivery.PLAN] = {'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw),
                                   'size': len(raw), 'browser_download_url': url}
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(delivery.subprocess, 'run', upload)
    plan = delivery.freeze_plan(selected.identity, tmp_path, tmp_path / 'plan.json')
    assert set(plan['targets']) == set(targets) and plan['sequence'] == 6
    assert plan['publishedSequences']['recipeCount'] == target_count
    assert len(plan['publishedSequences']['verified']) == target_count
    assert all(set(row) == {'artifact', 'sequence'} for row in plan['publishedSequences']['verified'])
    assert len(inventory_calls) == 1
    counts = Counter(reads)
    record_property('public_recipe_reads', json.dumps({url: counts[url] for url in recipe_urls}, sort_keys=True))
    record_property('public_metadata_reads', len(reads))
    assert {url: counts[url] for url in manifest_urls} == dict.fromkeys(manifest_urls, 1)
    assert counts[uploaded[delivery.PLAN]['browser_download_url']] == 1
    assert {url: counts[url] for url in recipe_urls} == dict.fromkeys(recipe_urls, 1)
    # Canonical applicationContract verification reads the new and promoted application zips once each (cached across targets).
    assert counts[plan['application']['application']['url']] == 1
    assert counts[original['application']['url']] == 1
    assert len(reads) == 2 * target_count + 3


@pytest.mark.parametrize('changed', ['target', 'url', 'sha256', 'size', 'manifest'])
def test_recipe_reuse_refuses_different_selection_and_still_reads_manifests(selected, changed):
    snapshot, public = copy.deepcopy(selected.snapshot), dict(selected.public)
    chosen = snapshot['catalog']['channels']['recommended']['linux-x86_64']
    cached = {delivery._recipe_key(item, target): None
              for target, item in snapshot['catalog']['channels']['recommended'].items()}
    rows = [{'name': Path(item['url']).name, 'state': 'uploaded', 'digest': 'sha256:' + item['sha256'],
             'browser_download_url': item['url'], 'size': item['size']}
            for item in snapshot['catalog']['channels']['recommended'].values()]
    reads = []
    def read(url, **kwargs):
        reads.append(url)
        return public.get(url, b'not the selected public recipe')
    proof = delivery.published_sequences(recipes=cached, read=read,
        api=lambda *args: [{'tag_name': 'v1.0.0', 'assets': rows}])
    assert all(cached.values())
    reads.clear()
    if changed == 'manifest':
        manifest_url = json.loads(public[chosen['url']])['manifest']['url']
        public[manifest_url] += b'changed'
        required_read = manifest_url
    else:
        replacement = dict(chosen)
        if changed == 'url':
            replacement['url'] = chosen['url'].replace('/v1.0.0/', '/v0.9.0/')
        elif changed == 'sha256':
            replacement['sha256'] = 'f' * 64
        elif changed == 'size':
            replacement['size'] += 1
        target = 'linux-aarch64' if changed == 'target' else 'linux-x86_64'
        for entries in snapshot['catalog']['channels'].values():
            entries[target] = replacement
        required_read = replacement['url']
    with pytest.raises(ValueError, match='different platform|differs from its selected bytes'):
        delivery.make_plan(selected.identity, snapshot, selected.runtimes, selected.assets,
                           sequences=proof, recipes=cached, read=read)
    assert required_read in reads


def test_recipe_reuse_keeps_legacy_ceiling_and_does_not_retain_unselected_bodies(selected):
    chosen = selected.snapshot['catalog']['channels']['recommended']
    cached = {delivery._recipe_key(item, target): None for target, item in chosen.items()}
    public = dict(selected.public)
    rows = [{'name': Path(item['url']).name, 'state': 'uploaded', 'digest': 'sha256:' + item['sha256'],
             'browser_download_url': item['url'], 'size': item['size']} for item in chosen.values()]
    original = selected.plan['targets']['linux-x86_64']['origin']['recipe']
    for schema, sequence in ((1, 93), (2, 4)):
        recipe = {**original, 'schemaVersion': schema, 'sequence': sequence}
        name = delivery.composition.recipe_name(recipe)
        raw = delivery.encoded(recipe)
        url = delivery.composition.RELEASE_URL + 'v1.0.0/' + name
        public[url] = raw
        rows.append({'name': name, 'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw),
                     'browser_download_url': url, 'size': len(raw)})
    reads = []
    def read(url, **kwargs):
        reads.append(url)
        return public[url]
    proof = delivery.published_sequences(recipes=cached, read=read,
        api=lambda *args: [{'tag_name': 'v1.0.0', 'assets': rows}])
    assert proof['maximum'] == 93 and proof['recipeCount'] == 4
    assert len(proof['verified']) == 3 and len(cached) == 2 and all(cached.values())
    assert rows[-2]['browser_download_url'] in reads  # Legacy body still establishes the ceiling.
    assert rows[-1]['browser_download_url'] not in reads  # Lower v2 stays in the complete inventory.
    plan = delivery.make_plan(selected.identity, selected.snapshot, selected.runtimes, selected.assets,
                              sequences=proof, recipes=cached, read=read)
    assert plan['sequence'] == 94
    assert all(reads.count(item['url']) == 1 for item in chosen.values())


def test_persisted_plan_is_reused_without_recapturing_channels_or_allocating_sequence(selected, tmp_path, monkeypatch):
    raw = delivery.encoded(selected.plan)
    row = {'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw), 'size': len(raw),
           'browser_download_url': delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN}
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {delivery.PLAN: row})
    monkeypatch.setattr(delivery, 'git_head', lambda root: selected.plan['revision'])
    monkeypatch.setattr(delivery, 'read_asset', lambda item, **kwargs: raw)
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: pytest.fail('must not reselect on recovery'))
    from scripts import consumer_release_handoff
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: (set(selected.runtimes), True))
    path = tmp_path / 'plan.json'
    assert delivery.freeze_plan(selected.identity, tmp_path, path) == selected.plan
    assert path.read_bytes() == raw


@pytest.mark.parametrize('damage, message', [
    ('bytes', 'differs from its selected bytes'),
    ('schema', 'Invalid frozen application delivery plan'),
    ('publisher', 'different publisher or source'),
    ('targets', 'source-declared platform set'),
    ('ceiling', 'exceeds its bound'),
])
def test_shared_plan_reader_preserves_exact_bytes_schema_identity_and_ceiling(selected, monkeypatch, damage, message):
    plan = copy.deepcopy(selected.plan)
    identity, targets = selected.identity, set(selected.runtimes)
    if damage == 'schema':
        plan['schemaVersion'] = 2
    elif damage == 'publisher':
        identity = {**identity, 'publisher': {'id': 101, 'attempt': 1}}
    elif damage == 'targets':
        targets = {'linux-x86_64'}
    raw = delivery.encoded(plan)
    item = {'url': delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN,
            'sha256': delivery.digest(raw), 'size': len(raw)}
    if damage == 'bytes':
        raw = raw[:-1] + b' '  # A same-length valid JSON edit still breaks the selected digest.
    elif damage == 'ceiling':
        item['size'] = delivery.MAX_PLAN_BYTES + 1
    reads = []
    def read(url, *, limit):
        reads.append((url, limit))
        return raw
    original_read = delivery.read_asset
    monkeypatch.setattr(delivery, 'read_asset', lambda item, **kwargs: original_read(item, read=read, **kwargs))
    with pytest.raises(ValueError, match=message):
        delivery.read_plan(item, selected=identity, targets=targets)
    assert reads == ([] if damage == 'ceiling' else [(item['url'], delivery.MAX_PLAN_BYTES)])


@pytest.mark.parametrize('existing', [False, True])
def test_plan_inventory_over_single_metadata_limit_keeps_exact_bytes(selected, tmp_path, monkeypatch, existing):
    plan = copy.deepcopy(selected.plan)
    entry = {'artifact': plan['targets']['linux-x86_64']['origin']['artifact'], 'sequence': 5}
    plan['publishedSequences']['verified'] = [entry] * 600
    plan['preparedToolRevision'] = 'e' * 40
    raw = delivery.encoded(plan)
    assert delivery.channels.MAX_METADATA < len(raw) < delivery.MAX_PLAN_BYTES
    row = {'state': 'uploaded', 'digest': 'sha256:' + delivery.digest(raw), 'size': len(raw),
           'browser_download_url': delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN}
    uploaded = []
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {delivery.PLAN: row} if existing or uploaded else {})
    monkeypatch.setattr(delivery, 'git_head', lambda root: selected.plan['revision'])
    monkeypatch.setattr(delivery, 'trusted_tools', lambda: 'e' * 40)
    from scripts import consumer_release_handoff
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: (set(selected.runtimes), True))
    limits = []
    def read(item, *, limit):
        limits.append(limit)
        return original_read(item, limit=limit, read=lambda url, **kwargs: raw)
    original_read = delivery.read_asset
    monkeypatch.setattr(delivery, 'read_asset', read)
    def make(*args, **kwargs):
        assert not existing, 'Recovery must not regenerate the plan'
        return copy.deepcopy(plan)
    monkeypatch.setattr(delivery, 'make_plan', make)
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: selected.snapshot)
    monkeypatch.setattr(delivery, 'published_sequences', lambda **kwargs: selected.sequences)
    def upload(command, **kwargs):
        assert not existing, 'Recovery must not upload again'
        uploaded.append(Path(command[4]).read_bytes())
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(delivery.subprocess, 'run', upload)
    path = tmp_path / 'large-plan.json'
    assert delivery.freeze_plan(selected.identity, tmp_path, path) == plan
    assert path.read_bytes() == raw
    assert limits == [delivery.MAX_PLAN_BYTES]
    assert uploaded == ([] if existing else [raw])
    with pytest.raises(ValueError, match='exceeds its bound'):
        original_read(delivery.asset(row), read=lambda *args, **kwargs: pytest.fail('must refuse before reading'))


def test_oversized_composite_plan_is_refused_before_upload(selected, tmp_path, monkeypatch):
    from scripts import consumer_release_handoff
    monkeypatch.setattr(consumer_release_handoff, 'delivery_policy', lambda root: (set(selected.runtimes), True))
    monkeypatch.setattr(delivery, 'git_head', lambda root: selected.plan['revision'])
    monkeypatch.setattr(delivery, 'inventory', lambda tag: {})
    monkeypatch.setattr(delivery, 'catalog_snapshot', lambda: selected.snapshot)
    monkeypatch.setattr(delivery, 'published_sequences', lambda **kwargs: selected.sequences)
    monkeypatch.setattr(delivery, 'make_plan', lambda *args, **kwargs: dict(selected.plan))
    monkeypatch.setattr(delivery, 'trusted_tools', lambda: 'e' * 40)
    monkeypatch.setattr(delivery, 'encoded', lambda value: b'x' * (delivery.MAX_PLAN_BYTES + 1))
    monkeypatch.setattr(delivery.subprocess, 'run', lambda *args, **kwargs: pytest.fail('must not upload'))
    with pytest.raises(ValueError, match='nothing was uploaded'):
        delivery.freeze_plan(selected.identity, tmp_path, tmp_path / 'oversized.json')


def test_recovery_tools_and_immutable_application_source_have_distinct_verified_roots(selected, tmp_path, monkeypatch):
    tools, source = tmp_path / 'tools', tmp_path / 'app'
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setenv('GITHUB_REPOSITORY', delivery.REPOSITORY)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setattr(delivery, 'git_head', lambda root: 'e' * 40 if root == tools else 'b' * 40)
    assert delivery.trusted_tools(tools) == 'e' * 40
    with pytest.raises(ValueError, match='exact canonical main'):
        delivery.trusted_tools(source)
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/unreviewed-change')
    with pytest.raises(ValueError, match='exact canonical main'):
        delivery.trusted_tools(tools)
    # Source identity remains independently bound, even if its old tooling is
    # the reason a new accepted main workflow was dispatched for recovery.
    assert delivery.validate_plan(selected.plan, selected=selected.identity)['revision'] == 'b' * 40


def test_runtime_reuse_still_refuses_changed_application_contract(selected, tmp_path):
    changed, _ = application(tmp_path, version='1.2.0', revision='d' * 40, requires=('worker==3.0.0',))
    with pytest.raises(ValueError, match='different runtime'):
        producer.release(changed, selected.runtimes['linux-x86_64'], tmp_path / 'out',
            application_url=asset(changed, tag='v1.2.0')['url'],
            runtime_url=asset(selected.runtimes['linux-x86_64'])['url'],
            manifest_url=delivery.composition.RELEASE_URL + 'v1.2.0/manifest.json',
            runtime_input_sha256=selected.plan['targets']['linux-x86_64']['runtimeInputSha256'], sequence=6)


def test_default_promotion_advances_experimental_only_with_exact_complete_native_smoke(selected, tmp_path):
    rows = new_selections(selected, tmp_path)
    original = copy.deepcopy(selected.snapshot['catalog'])
    next_catalog = delivery.promoted_catalog(selected.plan, rows)
    assert selected.snapshot['catalog'] == original
    expected_new = {target: row['artifact'] for target, row in rows.items()}
    assert next_catalog['channels']['experimental'] == expected_new
    assert next_catalog['channels']['preview'] == original['channels']['preview']
    assert next_catalog['channels']['recommended'] == original['channels']['recommended']

    # Explicit multi-channel override advances all requested channels together.
    all_channels = delivery.promoted_catalog(
        selected.plan, rows, target_channels='experimental,preview,recommended'
    )
    assert all(entries == expected_new for entries in all_channels['channels'].values())

    # Invalid or duplicate channel selections fail closed.
    with pytest.raises(ValueError, match='Recommended, Preview or Experimental'):
        delivery.parse_channels('canary')
    with pytest.raises(ValueError, match='Duplicate release channel'):
        delivery.parse_channels('experimental,experimental')
    with pytest.raises(ValueError, match='at least one release channel'):
        delivery.parse_channels([])
    assert delivery.parse_channels('') == ('experimental',)
    assert delivery.parse_channels(None) == ('experimental',)

    with pytest.raises(ValueError, match='every declared target'):
        delivery.promoted_catalog(selected.plan, {'linux-x86_64': rows['linux-x86_64']})
    rows['linux-aarch64']['smoke']['recipeSha256'] = '0' * 64
    with pytest.raises(ValueError, match='passed public-package smoke'):
        delivery.promoted_catalog(selected.plan, rows)


def api_catalog(selected, desired, *, change=None):
    original = delivery.encoded(selected.snapshot['catalog'])
    calls = []
    state = {'commit': selected.snapshot['commit'], 'catalog': original}
    if change == 'already-done':
        state.update(commit='f' * 40, catalog=delivery.encoded(desired))
    elif change == 'competing':
        competing = copy.deepcopy(selected.snapshot['catalog'])
        competing['channels']['experimental'] = {}
        state.update(commit='e' * 40, catalog=delivery.encoded(competing))
    elif change == 'unrelated-file':
        state['commit'] = '9' * 40
    expected_parent = state['commit']
    def api(*args, payload=None):
        calls.append((args, payload))
        endpoint = args[-1]
        if endpoint.endswith('/git/ref/heads/release-channels'):
            return {'object': {'sha': state['commit']}}
        if '/contents/channels.json?' in endpoint:
            return {'content': base64.b64encode(state['catalog']).decode()}
        if '/git/commits/' in endpoint:
            return {'tree': {'sha': 'd' * 40}}
        if endpoint.endswith('/git/trees'):
            assert payload['base_tree'] == 'd' * 40
            return {'sha': 'e' * 40}
        if endpoint.endswith('/git/commits'):
            assert payload['parents'] == [expected_parent]
            return {'sha': 'f' * 40}
        if endpoint.endswith('/git/refs/heads/release-channels'):
            assert payload == {'sha': 'f' * 40, 'force': False}
            if change == 'racing':
                state['commit'] = 'a' * 40
                raise RuntimeError('not a fast forward')
            state.update(commit='f' * 40, catalog=delivery.encoded(desired))
            if change == 'uncertain':
                raise RuntimeError('response was lost')
            return None
        pytest.fail(str(args))
    return api, calls


@pytest.mark.parametrize('change', [None, 'already-done', 'unrelated-file', 'uncertain', 'competing', 'racing'])
def test_one_cas_update_handles_reentry_and_uncertain_write_without_force(selected, tmp_path, change):
    desired = delivery.promoted_catalog(selected.plan, new_selections(selected, tmp_path))
    api, calls = api_catalog(selected, desired, change=change)
    if change in {'competing', 'racing'}:
        with pytest.raises((ValueError, RuntimeError), match='changed|not confirmed'):
            delivery.publish_catalog(selected.plan, desired, api=api)
    else:
        assert delivery.publish_catalog(selected.plan, desired, api=api) == 'f' * 40
    writes = [payload for args, payload in calls if 'PATCH' in args]
    assert len(writes) == (0 if change in {'already-done', 'competing'} else 1)


def test_public_readback_waits_on_normal_url_and_leaves_propagation_explicit(selected):
    desired = selected.snapshot['catalog']
    stale = copy.deepcopy(desired)
    stale['channels']['experimental'] = {}
    clock = [0]
    urls = []
    def read(url):
        urls.append(url)
        return delivery.encoded(stale if clock[0] < 30 else desired)
    def sleep(seconds):
        clock[0] += seconds
    result = delivery.public_readback(desired, read=read, sleep=sleep, clock=lambda: clock[0])
    assert result['sha256'] == delivery.digest(delivery.encoded(desired))
    assert clock[0] == 30 and set(urls) == {delivery.channels.CATALOG_URL}
    with pytest.raises(RuntimeError, match='propagation is pending'):
        delivery.public_readback(desired, read=lambda url: delivery.encoded(stale),
                                 sleep=sleep, clock=lambda: clock[0], timeout=16)


def test_newer_failed_target_cannot_be_replaced_by_older_success(selected, tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    for target in selected.plan['targets']:
        delivery.write(tmp_path / target / 'target.json', {'target': target,
            'kind': 'hosted-application-target', 'publisher': selected.plan['publisher'], 'workflowRun': 200,
            'planSha256': delivery.digest(delivery.encoded(selected.plan)), 'workflowAttempt': 1,
            'toolRevision': 'e' * 40, 'status': 'passed'})
        delivery.write(tmp_path / (target + '-2') / 'target.json', {'target': target,
            'kind': 'hosted-application-target', 'publisher': selected.plan['publisher'], 'workflowRun': 200,
            'planSha256': delivery.digest(delivery.encoded(selected.plan)), 'workflowAttempt': 2,
            'toolRevision': 'e' * 40, 'status': 'failed'})
    with pytest.raises(ValueError, match='latest target result'):
        delivery.target_results(selected.plan, tmp_path)


def smoke_fixture(plan):
    value = {'version': plan['version'], 'revision': plan['revision'], 'verified': True,
             'commonApplicationVerified': True,
             'assets': {Path(row['url']).name: row['sha256'] for row in plan['application'].values()}}
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        archive.writestr('verification.json', delivery.encoded(value))
    raw = stream.getvalue()
    run = {'id': 501, 'event': 'workflow_run', 'path': '.github/workflows/post-release.yml',
           'status': 'completed', 'conclusion': 'success', 'head_branch': 'main', 'run_attempt': 1,
           'head_sha': 'e' * 40, 'repository': {'full_name': delivery.REPOSITORY},
           'head_repository': {'full_name': delivery.REPOSITORY}}
    job = {'id': 502, 'name': 'resolve', 'conclusion': 'success', 'run_id': 501, 'run_attempt': 1,
           'head_sha': run['head_sha'], 'started_at': '2026-12-12T00:00:00Z', 'completed_at': '2026-12-12T00:02:00Z',
           'steps': [{'name': 'Verify and install the published assets outside the checkout', 'conclusion': 'success'}]}
    artifact = {'id': 503, 'name': 'published-asset-verification', 'expired': False,
                'digest': 'sha256:' + delivery.digest(raw), 'created_at': '2026-12-12T00:01:30Z',
                'workflow_run': {'id': 501, 'head_sha': run['head_sha']}}
    return run, [job], artifact, raw


def test_original_wheel_smoke_binds_actual_successful_install_and_all_distribution_hashes(selected):
    run, jobs, artifact, raw = smoke_fixture(selected.plan)
    result = delivery.installed_smoke_record(selected.plan, run, jobs, artifact, raw)
    assert result['status'] == 'passed' and result['runId'] == 501 and result['artifactId'] == 503
    jobs[0]['steps'][0]['conclusion'] = 'failure'
    with pytest.raises(ValueError, match='has not passed'):
        delivery.installed_smoke_record(selected.plan, run, jobs, artifact, raw)
    jobs[0]['steps'][0]['conclusion'] = 'success'
    plan = copy.deepcopy(selected.plan)
    plan['application']['wheel']['sha256'] = 'f' * 64
    with pytest.raises(ValueError, match='different application bytes'):
        delivery.installed_smoke_record(plan, run, jobs, artifact, raw)


@pytest.mark.parametrize('change', ['manual', 'failed', 'attempt', 'artifact', 'time', 'transport'])
def test_installed_smoke_rejects_wrong_owner_attempt_or_unverified_artifact(selected, change):
    run, jobs, artifact, raw = smoke_fixture(selected.plan)
    if change == 'manual':
        run['event'] = 'workflow_dispatch'
    elif change == 'failed':
        run['conclusion'] = 'failure'
    elif change == 'attempt':
        jobs[0]['run_attempt'] = 2
    elif change == 'artifact':
        artifact['workflow_run']['id'] = 600
    elif change == 'time':
        artifact['created_at'] = '2026-12-11T00:00:00Z'
    else:
        raw += b'changed'
    with pytest.raises(ValueError):
        delivery.installed_smoke_record(selected.plan, run, jobs, artifact, raw)


def test_native_probe_refuses_publication_token_before_executing_input(selected, tmp_path, monkeypatch):
    monkeypatch.setenv('GH_TOKEN', 'synthetic-publication-token')
    monkeypatch.setattr(delivery.smoke_owner, 'smoke', lambda *a: pytest.fail('no executable input should run'))
    with pytest.raises(ValueError, match='without a publication token'):
        delivery.qualify_target(selected.plan, 'linux-x86_64', tmp_path)


def test_hosted_target_uses_real_composition_and_seal_then_separate_native_owner(selected, tmp_path, monkeypatch):
    from scripts import platform_release
    target = 'linux-x86_64'
    output = tmp_path / 'evidence'
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setattr(delivery, 'git_head', lambda root: selected.plan['revision'])
    monkeypatch.setattr(delivery.channels, 'target', lambda: target)
    published = {}
    def fetch(item, destination):
        raw = selected.public[item['url']]
        assert len(raw) == item['size'] and delivery.digest(raw) == item['sha256']
        destination.write_bytes(raw)
        return destination
    monkeypatch.setattr(delivery.channels, 'fetch', fetch)
    def publish(root, repository, tag, revision, dist, **kwargs):
        assert repository == delivery.REPOSITORY and tag == 'v1.1.0' and revision == selected.plan['revision']
        receipt = delivery.read_json(kwargs['recipe_receipt'])
        seal = delivery.read_json(kwargs['host_archive_receipt'])
        assert kwargs['sealed_archive'].matches(seal)
        published.update(recipe=delivery.read_json(dist / receipt['recipe']['path']), seal=seal)
        archive = dist / seal['archive']
        manifest = delivery.bundles.validate_archive(archive, expected_archive_sha256=seal['sha256'],
            expected_sha256=seal['manifestSha256'], target=target)
        assert manifest['composition']['runtimeInputSha256'] == selected.plan['targets'][target]['runtimeInputSha256']
        assert manifest['version'] == '1.1.0' and manifest['source'] == 'b' * 40
        return {'published': True, 'advertised': False, 'existingAssetsUnchanged': True}
    monkeypatch.setattr(platform_release, 'publish_composition', publish)
    def smoke(item):
        assert not __import__('os').environ.get('GH_TOKEN')
        assert item == asset(output / 'recipe.json', tag='v1.1.0') | {'url': item['url']}
        return {'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'passed',
                'recipeSha256': item['sha256'], 'version': '1.1.0', 'revision': 'b' * 40, 'target': target}
    monkeypatch.setattr(delivery.smoke_owner, 'smoke', smoke)
    result = delivery.deliver_target(selected.plan, target, output, root=tmp_path)
    assert result['status'] == 'published' and result['runtimeRebuilt'] is False
    assert result['revision'] == 'b' * 40 and result['toolRevision'] == 'e' * 40
    assert not (output / 'smoke.json').exists()
    assert delivery.read_json(output / 'archive.json') == published['seal']
    monkeypatch.delenv('GH_TOKEN')
    result = delivery.qualify_target(selected.plan, target, output)
    assert result['status'] == 'passed' and result['phase'] == 'complete'
    assert result['smoke'] == delivery.read_json(output / 'smoke.json')
    assert {path.name for path in output.iterdir()} == {
        'archive.json', 'composition.json', 'publication.json', 'recipe.json', 'manifest.json', 'smoke.json', 'target.json'}


def test_completion_does_not_claim_legacy_or_wheel_success_from_channel_promotion(tmp_path):
    value = {'status': 'channels-promoted', 'tag': 'v1.1.0', 'version': '1.1.0', 'revision': 'b' * 40,
             'targets': {'linux-x86_64': {}}, 'installedPackageSmoke': {'status': 'passed'}}
    bridge = {'advertised': True, 'tag': 'v1.1.0', 'source': 'b' * 40, 'packageAssetsUnchanged': True,
              'provenance': 'hosted-composition', 'targets': ['linux-x86_64']}
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete(value, {**bridge, 'advertised': False}, tmp_path / 'no.json')
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete(value, None, tmp_path / 'no-bridge.json')
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete({**value, 'installedPackageSmoke': {'status': 'failed'}}, bridge, tmp_path / 'no.json')
    result = delivery.complete(value, bridge, tmp_path / 'complete.json')
    assert result['status'] == 'delivered' and result['legacyAdvertisement'] == bridge

    # Explicit recommended promotion still requires a verified legacy bridge.
    rec_value = {**value, 'promotedChannels': ['experimental', 'preview', 'recommended']}
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete(rec_value, None, tmp_path / 'rec-no-bridge.json')
    rec_done = delivery.complete(rec_value, bridge, tmp_path / 'rec-complete.json')
    assert rec_done['status'] == 'delivered' and rec_done['legacyAdvertisement'] == bridge

    # Staged experimental-only delivery defers legacy advertisement cleanly until recommended.
    exp_value = {**value, 'promotedChannels': ['experimental']}
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete({**exp_value, 'installedPackageSmoke': {'status': 'failed'}}, None, tmp_path / 'exp-fail.json')
    with pytest.raises(ValueError, match='cannot record a legacy recommended advertisement'):
        delivery.complete(exp_value, bridge, tmp_path / 'exp-bad-bridge.json')
    exp_done = delivery.complete(exp_value, None, tmp_path / 'exp-complete.json')
    assert exp_done['status'] == 'delivered'
    assert exp_done['legacyAdvertisement'] == {
        'advertised': False,
        'status': 'deferred-until-recommended',
        'promotedChannels': ['experimental'],
    }


def test_promote_cli_defaults_to_experimental_and_honors_explicit_channels(selected, tmp_path, monkeypatch):
    rows = new_selections(selected, tmp_path / 'rows')
    plan_path = tmp_path / 'plan.json'
    plan_path.write_bytes(delivery.encoded(selected.plan))
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setattr(delivery, 'trusted_tools', lambda: 'e' * 40)
    monkeypatch.setattr(delivery, 'target_results', lambda plan, folder: rows)
    monkeypatch.setattr(delivery.smoke_owner, 'public_recipe', lambda item, target, read: rows[target]['recipe'])
    monkeypatch.setattr(delivery, 'await_installed_smoke', lambda plan: {'status': 'passed', 'runId': 501})
    published_calls = []

    def fake_publish(plan, desired, *, api=None, target_channels=None):
        published_calls.append((target_channels, copy.deepcopy(desired)))
        return 'f' * 40

    monkeypatch.setattr(delivery, 'publish_catalog', fake_publish)
    monkeypatch.setattr(delivery, 'public_readback', lambda desired: {
        'url': delivery.channels.CATALOG_URL, 'sha256': delivery.digest(delivery.encoded(desired)), 'catalog': desired,
    })

    # 1. Default CLI invocation promotes experimental only and sets includes_recommended=false.
    out_exp = tmp_path / 'exp-out' / 'delivery.json'
    gh_out_exp = tmp_path / 'gh-exp.out'
    monkeypatch.delenv('DELIVERY_CHANNELS', raising=False)
    delivery.main(['promote', '--plan', str(plan_path), '--evidence', str(tmp_path),
                   '--output', str(out_exp), '--github-output', str(gh_out_exp)])
    exp_result = delivery.read_json(out_exp)
    assert exp_result['promotedChannels'] == ['experimental']
    assert exp_result['legacyAdvertisement'] == 'deferred-until-recommended'
    assert published_calls[-1][0] == ('experimental',)
    assert 'promoted_channels=experimental\n' in gh_out_exp.read_text()
    assert 'includes_recommended=false\n' in gh_out_exp.read_text()

    # 2. Explicit DELIVERY_CHANNELS override promotes all requested channels and sets includes_recommended=true.
    out_all = tmp_path / 'all-out' / 'delivery.json'
    gh_out_all = tmp_path / 'gh-all.out'
    monkeypatch.setenv('DELIVERY_CHANNELS', 'experimental,preview,recommended')
    delivery.main(['promote', '--plan', str(plan_path), '--evidence', str(tmp_path),
                   '--output', str(out_all), '--github-output', str(gh_out_all)])
    all_result = delivery.read_json(out_all)
    assert all_result['promotedChannels'] == ['experimental', 'preview', 'recommended']
    assert all_result['legacyAdvertisement'] == 'pending'
    assert published_calls[-1][0] == ('experimental', 'preview', 'recommended')
    assert 'promoted_channels=experimental,preview,recommended\n' in gh_out_all.read_text()
    assert 'includes_recommended=true\n' in gh_out_all.read_text()


def test_workflow_runs_hosted_native_matrix_and_keeps_probe_step_token_free():
    path = Path(__file__).parents[1] / '.github/workflows/release-delivery.yml'
    workflow = yaml.safe_load(path.read_text())
    triggers = workflow.get('on', workflow.get(True))
    assert triggers['workflow_run']['workflows'] == ['Publish application release']
    assert triggers['workflow_dispatch']['inputs']['publication_run_id']['required']
    assert triggers['workflow_dispatch']['inputs']['channels']['required'] is False
    assert workflow['concurrency']['group'] == 'application-delivery'
    assert workflow['concurrency']['cancel-in-progress'] is False
    jobs = workflow['jobs']
    resolve_step = next(step for step in jobs['resolve']['steps'] if step.get('id') == 'resolve')
    plan_step = next(step for step in jobs['plan']['steps'] if step.get('id') == 'plan')
    assert 'DELIVERY_CHANNELS' in resolve_step['env']
    assert 'DELIVERY_CHANNELS' in plan_step['env']
    native = jobs['deliver']
    line_ends = next(step for step in native['steps']
                     if step.get('run') == 'git config --global core.autocrlf false')
    assert line_ends['if'] == "runner.os == 'Windows'"
    assert all(native['steps'].index(line_ends) < index
               for index, step in enumerate(native['steps'])
               if step.get('uses', '').startswith('actions/checkout@'))
    assert native['runs-on'] == '${{ matrix.runner }}'
    assert native['strategy']['fail-fast'] is False
    probe = next(step for step in native['steps'] if 'release_delivery.py smoke' in step.get('run', ''))
    assert set(probe['env']) == {'DELIVERY_TARGET'}
    assert 'env' not in native and 'env' not in workflow
    for job in jobs.values():
        checkouts = [step for step in job['steps'] if step.get('uses', '').startswith('actions/checkout@')]
        assert checkouts[0]['with']['ref'] == '${{ github.sha }}'
        assert all(step['with']['persist-credentials'] is False for step in checkouts)
        if job is not jobs['resolve']:
            assert len(checkouts) == 2
            assert checkouts[1]['with']['ref'] == '${{ needs.resolve.outputs.revision }}'
            assert checkouts[1]['with']['path'] == 'release-source'
    assert jobs['promote']['needs'] == ['resolve', 'plan', 'deliver']
    run_steps = [step for step in jobs['promote']['steps'] if 'run' in step]
    commands = [step['run'] for step in run_steps]
    assert 'release_delivery.py promote' in commands[0]
    assert run_steps[0].get('id') == 'promote'
    assert 'DELIVERY_CHANNELS' in run_steps[0]['env']
    assert '--github-output "$GITHUB_OUTPUT"' in commands[0]
    assert 'advertise-composed' in commands[1]
    assert run_steps[1].get('if') == "steps.promote.outputs.includes_recommended == 'true'"
    assert 'cd "$GITHUB_WORKSPACE/release-source"' in commands[1]
    assert '"$GITHUB_WORKSPACE/scripts/release.py"' in commands[1]
    assert 'release_delivery.py complete' in commands[2]
    assert 'INCLUDES_RECOMMENDED' in run_steps[2]['env']
    assert all('self-hosted' not in str(job) for job in jobs.values())
    assert triggers['workflow_dispatch']['inputs']['native_candidates']['required'] is False
    assert 'DELIVERY_NATIVE_CANDIDATES' in plan_step['env'] and 'ARTIFACTS_READ_TOKEN' in plan_step['env']
    target_step = next(step for step in native['steps'] if 'release_delivery.py target' in step.get('run', ''))
    assert 'ARTIFACTS_READ_TOKEN' in target_step['env']
    packaging_step = next(step for step in native['steps'] if "'packaging==25.0'" in step.get('run', ''))
    assert native['steps'].index(packaging_step) < native['steps'].index(target_step)


def test_promote_release_channels_workflow_shares_transaction_concurrency_and_advertises_recommended():
    path = Path(__file__).parents[1] / '.github/workflows/promote-release-channels.yml'
    workflow = yaml.safe_load(path.read_text())
    triggers = workflow.get('on', workflow.get(True))
    inputs = triggers['workflow_dispatch']['inputs']
    assert inputs['version']['required'] is True
    assert inputs['channels']['required'] is True
    assert inputs['delivery_run_id']['required'] is False
    assert workflow['concurrency'] == {'group': 'application-delivery', 'cancel-in-progress': False}
    job = workflow['jobs']['promote']
    assert job['concurrency'] == {'group': 'release-channels-write', 'cancel-in-progress': False}
    steps = job['steps']
    promote_step = next(step for step in steps if step.get('id') == 'promote')
    assert 'promote-staged' in promote_step['run']
    advertise_step = next(step for step in steps if 'advertise-composed' in str(step.get('run', '')))
    assert advertise_step['if'] == "steps.promote.outputs.includes_recommended == 'true'"
    complete_step = next(step for step in steps if 'release_delivery.py complete' in str(step.get('run', '')))
    assert 'INCLUDES_RECOMMENDED' in complete_step['env']


def test_early_channel_validation_fails_fast_in_resolve_and_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(delivery, 'trusted_tools', lambda: 'e' * 40)
    monkeypatch.setattr(delivery, 'identity', lambda *a, **k: pytest.fail('must validate channels before identity'))
    monkeypatch.setattr(delivery, 'freeze_plan', lambda *a, **k: pytest.fail('must validate channels before freeze_plan'))
    monkeypatch.setenv('DELIVERY_CHANNELS', 'canary')
    with pytest.raises(ValueError, match='Recommended, Preview or Experimental'):
        delivery.main(['resolve', '--output', str(tmp_path / 'pub.json'), '--github-output', str(tmp_path / 'out')])
    monkeypatch.setenv('DELIVERY_CHANNELS', 'experimental,experimental')
    with pytest.raises(ValueError, match='Duplicate release channel'):
        delivery.main(['plan', '--source-root', str(tmp_path),
                       '--output', str(tmp_path / 'plan.json'), '--github-output', str(tmp_path / 'out')])


def test_make_plan_anchors_retention_on_experimental_and_falls_back_to_recommended(selected, tmp_path):
    # Experimental is ahead (1.0.5) while recommended lags at 1.0.0; make_plan for 1.1.0 retains experimental.
    snapshot = copy.deepcopy(selected.snapshot)
    public = dict(selected.public)
    exp_artifacts = {}
    for target in selected.runtimes:
        rec = copy.deepcopy(selected.plan['targets'][target]['origin']['recipe'])
        rec['version'] = '1.0.5'
        rec['sequence'] = 6
        rec['application'] = {**rec['application'], 'url': delivery.composition.RELEASE_URL + 'v1.0.5/amplifier-application-1.0.5.zip'}
        rec['runtime'] = {**rec['runtime'], 'url': delivery.composition.RELEASE_URL + f'v1.0.5/runtime-{target}.zip'}
        manifest = json.loads(public[rec['manifest']['url']])
        manifest['version'] = '1.0.5'
        manifest_raw = delivery.encoded(manifest)
        manifest_url = delivery.composition.RELEASE_URL + f'v1.0.5/manifest-{target}.json'
        public[manifest_url] = manifest_raw
        rec['manifest'] = {'url': manifest_url, 'sha256': delivery.digest(manifest_raw), 'size': len(manifest_raw)}
        raw = delivery.encoded(rec)
        url = delivery.composition.RELEASE_URL + 'v1.0.5/' + delivery.composition.recipe_name(rec)
        public[url] = raw
        exp_artifacts[target] = {'url': url, 'sha256': delivery.digest(raw), 'size': len(raw)}
    snapshot['catalog']['channels']['experimental'] = exp_artifacts
    plan = delivery.make_plan(
        selected.identity, snapshot, selected.runtimes, selected.assets,
        sequences={**selected.sequences, 'maximum': 6}, read=lambda url, **kw: public[url],
    )
    assert plan['sequence'] == 7
    for target in selected.runtimes:
        assert plan['targets'][target]['origin']['recipe']['version'] == '1.0.5'
        assert '/v1.0.5/' in plan['targets'][target]['origin']['recipe']['runtime']['url']

    # When experimental is empty, retention falls back cleanly to recommended.
    empty_exp = copy.deepcopy(selected.snapshot)
    empty_exp['catalog']['channels']['experimental'] = {}
    fallback_plan = delivery.make_plan(
        selected.identity, empty_exp, selected.runtimes, selected.assets,
        sequences=selected.sequences, read=selected.read,
    )
    for target in selected.runtimes:
        assert fallback_plan['targets'][target]['origin']['recipe']['version'] == '1.0.0'


def test_staged_promotion_end_to_end_across_intervening_experimental_delivery(selected, tmp_path, monkeypatch):
    """End-to-end staged lifecycle across separate invocations:
    v1.1.0 -> experimental -> intervening v1.2.0 -> experimental -> v1.1.0 -> preview -> v1.1.0 -> recommended.
    """
    rows_110 = new_selections(selected, tmp_path / 'v110')
    plan_110 = selected.plan
    plan_110_raw = delivery.encoded(plan_110)
    plan_110_sha = delivery.digest(plan_110_raw)

    # Mutable simulated remote state for public assets and release-channels/channels.json.
    public = dict(selected.public)
    public[delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN] = plan_110_raw
    for target, row in rows_110.items():
        raw = delivery.encoded(row['recipe'])
        row['artifact'] = {'url': row['artifact']['url'], 'sha256': delivery.digest(raw), 'size': len(raw)}
        row['smoke']['recipeSha256'] = row['artifact']['sha256']
        public[row['artifact']['url']] = raw

    catalog_state = {
        'commit': selected.snapshot['commit'],
        'raw': delivery.encoded(selected.snapshot['catalog']),
    }

    def fake_snapshot():
        raw = catalog_state['raw']
        return {'commit': catalog_state['commit'], 'sha256': delivery.digest(raw), 'catalog': json.loads(raw)}

    def fake_publish(plan, desired, *, api=None, target_channels=None, expected_sha256=None):
        expected = expected_sha256 if expected_sha256 is not None else plan['catalogBefore']['sha256']
        assert expected == delivery.digest(catalog_state['raw']), 'CAS digest must match current channels.json'
        next_raw = delivery.encoded(desired)
        next_commit = delivery.digest(next_raw)[:40]
        catalog_state.update(commit=next_commit, raw=next_raw)
        return next_commit

    def fake_readback(desired):
        raw = catalog_state['raw']
        assert json.loads(raw) == desired
        return {'url': delivery.channels.CATALOG_URL, 'sha256': delivery.digest(raw), 'catalog': desired}

    # Step 1: Initial v1.1.0 delivery to experimental only.
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setattr(delivery, 'target_results', lambda plan, folder: rows_110)
    monkeypatch.setattr(delivery.smoke_owner, 'public_recipe', lambda item, target, read: rows_110[target]['recipe'])
    monkeypatch.setattr(delivery, 'await_installed_smoke', lambda plan: {'status': 'passed', 'runId': 501})
    monkeypatch.setattr(delivery, 'publish_catalog', fake_publish)
    monkeypatch.setattr(delivery, 'public_readback', fake_readback)

    exp_110 = delivery.promote(plan_110, tmp_path / 'unused', tmp_path / 'step1' / 'delivery.json')
    exp_110_done = delivery.complete(exp_110, None, tmp_path / 'step1' / 'complete.json')
    assert exp_110['promotedChannels'] == ['experimental']
    assert exp_110_done['legacyAdvertisement']['status'] == 'deferred-until-recommended'

    # Step 2: Intervening newer v1.2.0 delivers to experimental only, advancing channels.json.
    v120_catalog = json.loads(catalog_state['raw'])
    v120_artifacts = {}
    for target, row in rows_110.items():
        rec_120 = copy.deepcopy(row['recipe'])
        rec_120['version'] = '1.2.0'
        rec_120['revision'] = '9' * 40
        rec_120['sequence'] = 7
        raw_120 = delivery.encoded(rec_120)
        url_120 = delivery.composition.RELEASE_URL + 'v1.2.0/' + delivery.composition.recipe_name(rec_120)
        public[url_120] = raw_120
        v120_artifacts[target] = {'url': url_120, 'sha256': delivery.digest(raw_120), 'size': len(raw_120)}
        v120_catalog['channels']['experimental'][target] = v120_artifacts[target]
    catalog_state['raw'] = delivery.encoded(v120_catalog)
    catalog_state['commit'] = '7' * 40

    # Verify stale catalogBefore CAS would fail if reused, proving fresh CAS is required.
    assert delivery.digest(catalog_state['raw']) != plan_110['catalogBefore']['sha256']

    inv_110 = {
        delivery.PLAN: {
            'name': delivery.PLAN, 'state': 'uploaded', 'size': len(plan_110_raw),
            'digest': 'sha256:' + plan_110_sha,
            'browser_download_url': delivery.composition.RELEASE_URL + 'v1.1.0/' + delivery.PLAN,
        }
    }

    # Step 3: Staged promotion of v1.1.0 to preview on a later main SHA.
    monkeypatch.setenv('GITHUB_RUN_ID', '301')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'f' * 40)
    prev_110 = delivery.promote_staged(
        '1.1.0', 'preview', tmp_path / 'step3' / 'delivery.json',
        read=lambda url, **kw: public[url],
        inventory_fn=lambda tag: inv_110,
        snapshot_fn=fake_snapshot,
        publish_fn=fake_publish,
        readback_fn=fake_readback,
        evidence_fn=lambda plan, psha, delivery_run_id=None: exp_110,
    )
    prev_done = delivery.complete(prev_110, None, tmp_path / 'step3' / 'complete.json')
    assert prev_110['promotedChannels'] == ['preview']
    assert prev_110['delivery'] == exp_110['delivery']
    assert prev_110['promotion'] == {'id': 301, 'attempt': 1, 'revision': 'f' * 40}
    assert prev_done['legacyAdvertisement']['status'] == 'deferred-until-recommended'
    live_after_prev = json.loads(catalog_state['raw'])
    assert live_after_prev['channels']['experimental'] == v120_artifacts  # Newer experimental untouched!
    assert live_after_prev['channels']['preview'] == {t: r['artifact'] for t, r in rows_110.items()}
    assert live_after_prev['channels']['recommended'] == selected.snapshot['catalog']['channels']['recommended']

    # Idempotent re-promotion of v1.1.0 to preview succeeds; downgrading experimental from v1.2.0 to v1.1.0 fails!
    delivery.promote_staged(
        'v1.1.0', 'preview', tmp_path / 'step3-idem' / 'delivery.json',
        read=lambda url, **kw: public[url],
        inventory_fn=lambda tag: inv_110,
        snapshot_fn=fake_snapshot,
        publish_fn=fake_publish,
        readback_fn=fake_readback,
        evidence_fn=lambda plan, psha, delivery_run_id=None: exp_110,
    )
    with pytest.raises(ValueError, match='refusing to downgrade'):
        delivery.promote_staged(
            '1.1.0', 'experimental', tmp_path / 'step3-downgrade' / 'delivery.json',
            read=lambda url, **kw: public[url],
            inventory_fn=lambda tag: inv_110,
            snapshot_fn=fake_snapshot,
            publish_fn=fake_publish,
            readback_fn=fake_readback,
            evidence_fn=lambda plan, psha, delivery_run_id=None: exp_110,
        )

    # Step 4: Staged promotion of v1.1.0 to recommended + legacy completion gate.
    monkeypatch.setenv('GITHUB_RUN_ID', '302')
    monkeypatch.setenv('GITHUB_SHA', '8' * 40)
    rec_110 = delivery.promote_staged(
        '1.1.0', 'recommended', tmp_path / 'step4' / 'delivery.json',
        read=lambda url, **kw: public[url],
        inventory_fn=lambda tag: inv_110,
        snapshot_fn=fake_snapshot,
        publish_fn=fake_publish,
        readback_fn=fake_readback,
        evidence_fn=lambda plan, psha, delivery_run_id=None: exp_110,
    )
    assert rec_110['promotedChannels'] == ['recommended']
    assert rec_110['legacyAdvertisement'] == 'pending'
    live_after_rec = json.loads(catalog_state['raw'])
    assert live_after_rec['channels']['experimental'] == v120_artifacts
    assert live_after_rec['channels']['preview'] == {t: r['artifact'] for t, r in rows_110.items()}
    assert live_after_rec['channels']['recommended'] == {t: r['artifact'] for t, r in rows_110.items()}

    # Complete refuses without legacy bridge when recommended is promoted, succeeds with verified bridge.
    with pytest.raises(ValueError, match='remains open'):
        delivery.complete(rec_110, None, tmp_path / 'step4' / 'fail.json')
    bridge = {
        'advertised': True, 'tag': 'v1.1.0', 'source': 'b' * 40,
        'packageAssetsUnchanged': True, 'provenance': 'hosted-composition',
        'targets': sorted(rows_110),
    }
    rec_done = delivery.complete(rec_110, bridge, tmp_path / 'step4' / 'complete.json')
    assert rec_done['status'] == 'delivered' and rec_done['legacyAdvertisement'] == bridge


def test_find_delivery_evidence_discovers_and_verifies_original_delivery_artifact(selected, tmp_path):
    rows = new_selections(selected, tmp_path / 'rows')
    plan = selected.plan
    plan_sha = delivery.digest(delivery.encoded(plan))
    rec = {
        'schemaVersion': 1, 'kind': 'hosted-application-delivery-result', 'status': 'channels-promoted',
        'publisher': plan['publisher'], 'version': plan['version'], 'revision': plan['revision'],
        'tag': plan['tag'], 'sequence': plan['sequence'], 'planSha256': plan_sha,
        'promotedChannels': ['experimental'],
        'delivery': {'id': 200, 'attempt': 1, 'revision': 'e' * 40},
        'installedPackageSmoke': {'status': 'passed', 'runId': 501},
        'targets': rows,
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        zf.writestr('delivery.json', delivery.encoded(rec))
    raw_zip = buf.getvalue()
    art_row = {
        'id': 901, 'name': 'delivery-result-200-1', 'expired': False,
        'size_in_bytes': len(raw_zip), 'digest': 'sha256:' + delivery.digest(raw_zip),
        'workflow_run': {'id': 200, 'head_sha': 'e' * 40},
    }
    run_row = {
        'id': 200, 'run_attempt': 1, 'head_sha': 'e' * 40, 'head_branch': 'main',
        'path': '.github/workflows/release-delivery.yml', 'event': 'workflow_run',
        'status': 'completed', 'conclusion': 'success', 'created_at': '2026-12-20T00:05:00Z',
        'repository': {'full_name': delivery.REPOSITORY},
        'head_repository': {'full_name': delivery.REPOSITORY},
    }

    def fake_api(*args):
        ep = args[-1]
        if ep.endswith('/runs/100/attempts/1'):
            return {'id': 100, 'created_at': '2026-12-20T00:00:00Z'}
        if 'workflows/release-delivery.yml/runs?' in ep:
            return {'workflow_runs': [run_row]}
        if ep.endswith('/runs/200'):
            return run_row
        if '/runs/200/artifacts?' in ep:
            return [{'artifacts': [art_row]}]
        pytest.fail(ep)

    discovered = delivery.find_delivery_evidence(plan, plan_sha, api=fake_api, download=lambda aid: raw_zip)
    assert discovered == rec
    explicit = delivery.find_delivery_evidence(plan, plan_sha, delivery_run_id=200, api=fake_api, download=lambda aid: raw_zip)
    assert explicit == rec
    with pytest.raises(ValueError, match='transport digest mismatch'):
        delivery.find_delivery_evidence(plan, plan_sha, delivery_run_id=200, api=fake_api, download=lambda aid: raw_zip + b'x')


def _fake_native_candidate(target, *, run_id=9001, attempt=1, artifact_id=5001, sha='c' * 64):
    repo, workflow, artifact_name = delivery.NATIVE_PRODUCERS[target]
    return {
        'repository': repo,
        'workflow': workflow,
        'runId': run_id,
        'attempt': attempt,
        'headSha': 'd' * 40,
        'artifact': {'id': artifact_id, 'name': artifact_name, 'size': 123456, 'sha256': sha},
    }


def test_parse_and_resolve_native_candidates_enforces_canonical_producers():
    parsed = delivery.parse_native_candidates(json.dumps({
        'linux-x86_64': {'run_id': 101},
        'darwin-aarch64': {'run_id': 202, 'attempt': 2},
    }))
    assert parsed['linux-x86_64']['repository'] == delivery.REPOSITORY
    assert parsed['linux-x86_64']['artifactName'] == 'consumer-host-linux-x86_64'
    assert parsed['darwin-aarch64']['repository'] == delivery.MACOS_SIGNING_REPOSITORY
    assert parsed['darwin-aarch64']['artifactName'] == 'amplifier-unified-signed-host-darwin-aarch64'
    # Unsigned darwin candidate from amplifier-unified must be refused.
    with pytest.raises(ValueError, match=delivery.MACOS_SIGNING_REPOSITORY):
        delivery.parse_native_candidates(json.dumps({
            'darwin-aarch64': {'run_id': 101, 'repository': delivery.REPOSITORY},
        }))
    with pytest.raises(ValueError, match='Unsupported native candidate target'):
        delivery.parse_native_candidates(json.dumps({'freebsd-x86_64': {'run_id': 101}}))
    with pytest.raises(ValueError, match='must be'):
        delivery.parse_native_candidates(json.dumps({
            'linux-x86_64': {'run_id': 101, 'artifact': 'wrong-artifact'},
        }))

    def api(*args):
        endpoint = args[-1]
        if endpoint == f'repos/{delivery.REPOSITORY}/actions/runs/101':
            return {'id': 101, 'status': 'completed', 'conclusion': 'success', 'run_attempt': 1,
                    'path': '.github/workflows/consumer-host-candidates.yml',
                    'repository': {'full_name': delivery.REPOSITORY}, 'head_sha': 'a' * 40}
        if endpoint == f'repos/{delivery.REPOSITORY}/actions/runs/101/artifacts?per_page=100':
            return [{'artifacts': [{'id': 701, 'name': 'consumer-host-linux-x86_64', 'expired': False,
                                    'size_in_bytes': 4096, 'digest': 'sha256:' + '1' * 64}]}]
        if endpoint == f'repos/{delivery.MACOS_SIGNING_REPOSITORY}/actions/runs/202/attempts/2':
            return {'id': 202, 'status': 'completed', 'conclusion': 'success', 'run_attempt': 2,
                    'path': '.github/workflows/signed-host-candidate.yml',
                    'repository': {'full_name': delivery.MACOS_SIGNING_REPOSITORY}, 'head_sha': 'b' * 40}
        if endpoint == f'repos/{delivery.MACOS_SIGNING_REPOSITORY}/actions/runs/202/artifacts?per_page=100':
            return [{'artifacts': [{'id': 702, 'name': 'amplifier-unified-signed-host-darwin-aarch64',
                                    'expired': False, 'size_in_bytes': 8192, 'digest': 'sha256:' + '2' * 64}]}]
        raise AssertionError(f'Unexpected API call: {args}')

    resolved = delivery.resolve_native_candidates(parsed, api=api)
    assert resolved['linux-x86_64']['artifact'] == {
        'id': 701, 'name': 'consumer-host-linux-x86_64', 'size': 4096, 'sha256': '1' * 64}
    assert resolved['darwin-aarch64']['attempt'] == 2
    assert resolved['darwin-aarch64']['artifact']['id'] == 702

    # Non-success or expired artifact must fail loudly.
    def failed_api(*args):
        if args[-1].endswith('/runs/101'):
            return {'id': 101, 'status': 'completed', 'conclusion': 'failure', 'run_attempt': 1,
                    'path': '.github/workflows/consumer-host-candidates.yml',
                    'repository': {'full_name': delivery.REPOSITORY}, 'head_sha': 'a' * 40}
        raise AssertionError(args)

    with pytest.raises(ValueError, match='not a successful'):
        delivery.resolve_native_candidates({'linux-x86_64': parsed['linux-x86_64']}, api=failed_api)


def test_plan_supports_selected_native_candidates_all_or_mixed(selected):
    # Mixed plan: one target uses a fresh native candidate, the other retains recommended.
    target = 'linux-x86_64'
    other = next(t for t in sorted(selected.runtimes) if t != target)
    mixed_candidates = {target: _fake_native_candidate(target)}
    mixed = delivery.make_plan(
        selected.identity, selected.snapshot, selected.runtimes, selected.assets,
        sequences=selected.sequences, read=selected.read, native_candidates=mixed_candidates,
    )
    assert mixed['runtimePolicy'] == 'selected-native-candidates'
    assert mixed['targets'][target] == {'nativeCandidate': mixed_candidates[target]}
    assert 'origin' in mixed['targets'][other]
    assert delivery.validate_plan(mixed, selected=selected.identity, targets=selected.runtimes) == mixed

    # All-targets fresh native candidates plan.
    all_candidates = {target: _fake_native_candidate(target, run_id=9000 + i)
                      for i, target in enumerate(sorted(selected.runtimes))}
    full = delivery.make_plan(
        selected.identity, selected.snapshot, selected.runtimes, selected.assets,
        sequences=selected.sequences, read=selected.read, native_candidates=all_candidates,
    )
    assert full['runtimePolicy'] == 'selected-native-candidates'
    assert all('nativeCandidate' in row for row in full['targets'].values())
    assert delivery.validate_plan(full, selected=selected.identity, targets=selected.runtimes) == full

    # Invalid policy mismatch is refused.
    bad = json.loads(delivery.encoded(mixed))
    bad['runtimePolicy'] = 'retain-compatible-recommended'
    with pytest.raises(ValueError, match='selected-native-candidates'):
        delivery.validate_plan(bad)


def test_hosted_target_with_native_candidate_publishes_and_binds_evidence(selected, tmp_path, monkeypatch):
    from scripts import platform_release
    target = 'linux-x86_64'
    candidate = _fake_native_candidate(target)
    plan = delivery.make_plan(
        selected.identity, selected.snapshot, selected.runtimes, selected.assets,
        sequences=selected.sequences, read=selected.read, native_candidates={target: candidate},
    )
    output = tmp_path / 'evidence'
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setattr(delivery, 'git_head', lambda root: plan['revision'])
    monkeypatch.setattr(delivery.channels, 'target', lambda: target)

    def fetch(item, destination):
        raw = selected.public[item['url']]
        assert len(raw) == item['size'] and delivery.digest(raw) == item['sha256']
        destination.write_bytes(raw)
        return destination

    monkeypatch.setattr(delivery.channels, 'fetch', fetch)

    # Supply a realistic extracted native candidate directory containing the split runtime.
    old_runtime_item = selected.plan['targets'][target]['origin']['recipe']['runtime']
    old_runtime_bytes = selected.public[old_runtime_item['url']]
    runtime_name = f'amplifier-runtime-1.1.0-{target}.zip'

    def fake_download(cand, dest):
        assert cand == candidate
        dest = Path(dest)
        (dest / 'composition').mkdir(parents=True)
        (dest / 'composition' / runtime_name).write_bytes(old_runtime_bytes)
        (dest / 'composition/inputs.json').write_text(json.dumps({
            'runtime': {
                'name': runtime_name,
                'sha256': delivery.digest(old_runtime_bytes),
                'size': len(old_runtime_bytes),
                'inputSha256': selected.plan['targets'][target]['runtimeInputSha256'],
            }
        }))
        return dest

    seen_native_original = []

    def publish(root, repository, tag, revision, dist, **kwargs):
        seen_native_original.append(kwargs['native_original'])
        if kwargs['native_original'] is not None:
            assert (dist / runtime_name).read_bytes() == old_runtime_bytes
        return {'published': True, 'advertised': False, 'existingAssetsUnchanged': True}

    monkeypatch.setattr(platform_release, 'publish_composition', publish)

    result = delivery.deliver_target(plan, target, output, root=tmp_path, download_native=fake_download)
    assert result['status'] == 'published' and result['runtimeRebuilt'] is True
    assert result['nativeCandidate'] == candidate
    assert len(seen_native_original) == 1 and seen_native_original[0] is not None
    recipe = delivery.read_json(output / 'recipe.json')
    assert recipe['runtime']['url'] == delivery.composition.RELEASE_URL + 'v1.1.0/' + runtime_name
    assert delivery.bound_recipe(plan, target, recipe) == recipe

    # Verify target_results refuses tampered nativeCandidate provenance.
    monkeypatch.delenv('GH_TOKEN')
    monkeypatch.setattr(delivery.smoke_owner, 'smoke', lambda item: {
        'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'passed',
        'recipeSha256': item['sha256'], 'version': '1.1.0', 'revision': 'b' * 40, 'target': target,
    })
    delivery.qualify_target(plan, target, output)
    # Build matching evidence for the retained target too so target_results runs end-to-end.
    other = next(t for t in sorted(selected.runtimes) if t != target)
    other_dir = tmp_path / 'evidence-other'
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setattr(delivery.channels, 'target', lambda: other)
    delivery.deliver_target(plan, other, other_dir, root=tmp_path)
    monkeypatch.delenv('GH_TOKEN')
    monkeypatch.setattr(delivery.smoke_owner, 'smoke', lambda item: {
        'schemaVersion': 1, 'scope': 'public-composed-package', 'status': 'passed',
        'recipeSha256': item['sha256'], 'version': '1.1.0', 'revision': 'b' * 40, 'target': other,
    })
    delivery.qualify_target(plan, other, other_dir)

    import shutil
    all_evidence = tmp_path / 'all-evidence'
    shutil.copytree(output, all_evidence / target)
    shutil.copytree(other_dir, all_evidence / other)
    collected = delivery.target_results(plan, all_evidence)
    assert set(collected) == {target, other}

    # Tampering nativeCandidate in target.json must fail target_results.
    tampered = delivery.read_json(all_evidence / target / 'target.json')
    tampered['nativeCandidate']['runId'] = 999999
    (all_evidence / target / 'target.json').write_bytes(delivery.encoded(tampered))
    with pytest.raises(ValueError, match='native candidate evidence differs'):
        delivery.target_results(plan, all_evidence)


def test_download_native_artifact_verifies_digest_and_extracts_safely(tmp_path, monkeypatch):
    import http.server
    import threading

    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, 'w') as zf:
        zf.writestr('composition/inputs.json', '{"ok":true}')
    payload = archive_bytes.getvalue()
    candidate = _fake_native_candidate('linux-x86_64', sha=delivery.digest(payload))
    candidate['artifact']['size'] = len(payload)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        blob_url = f'http://127.0.0.1:{server.server_port}/blob.zip'

        class FakeOpener:
            def open(self, req, timeout=60):
                assert req.headers['Authorization'] == 'Bearer tok-123'
                raise delivery.urllib.error.HTTPError(
                    req.full_url, 302, 'Found', {'Location': blob_url}, None)

        real_build = delivery.urllib.request.build_opener
        monkeypatch.setattr(
            delivery.urllib.request, 'build_opener',
            lambda *a: FakeOpener() if a else real_build(),
        )
        extracted = delivery.download_native_artifact(candidate, tmp_path / 'native', token='tok-123')
        assert (extracted / 'composition/inputs.json').read_text() == '{"ok":true}'
        assert not (tmp_path / 'native.zip').exists()

        bad = json.loads(delivery.encoded(candidate))
        bad['artifact']['sha256'] = '0' * 64
        with pytest.raises(ValueError, match='differs from its frozen SHA256'):
            delivery.download_native_artifact(bad, tmp_path / 'native-bad', token='tok-123')
    finally:
        server.shutdown()
        server.server_close()


def test_deliver_target_fetches_earlier_original_application_for_native_candidate(selected, tmp_path, monkeypatch):
    from scripts import platform_release
    target = 'linux-x86_64'
    candidate = _fake_native_candidate(target, run_id=88888, artifact_id=77777)
    plan = delivery.make_plan(
        selected.identity, selected.snapshot, selected.runtimes, selected.assets,
        sequences=selected.sequences, read=selected.read,
        native_candidates={target: candidate},
    )
    output = tmp_path / 'out'
    monkeypatch.setenv('GITHUB_RUN_ID', '200')
    monkeypatch.setenv('GITHUB_RUN_ATTEMPT', '1')
    monkeypatch.setenv('GITHUB_SHA', 'e' * 40)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-token')
    monkeypatch.setattr(delivery, 'git_head', lambda root: plan['revision'])
    monkeypatch.setattr(delivery.channels, 'target', lambda: target)

    original_app_name = 'amplifier-application-1.0.0.zip'
    original_app_url = delivery.composition.RELEASE_URL + 'v1.0.0/' + original_app_name
    original_app_bytes = b'synthetic-original-application-archive-1.0.0'
    public = {**selected.public, original_app_url: original_app_bytes}

    fetched_urls = []

    def fetch(item, destination):
        fetched_urls.append(item['url'])
        raw = public[item['url']]
        assert len(raw) == item['size'] and delivery.digest(raw) == item['sha256']
        destination.write_bytes(raw)
        return destination

    monkeypatch.setattr(delivery.channels, 'fetch', fetch)

    old_runtime_item = selected.plan['targets'][target]['origin']['recipe']['runtime']
    old_runtime_bytes = selected.public[old_runtime_item['url']]
    runtime_name = f'amplifier-runtime-1.0.0-{target}.zip'

    def fake_download(cand, dest):
        dest = Path(dest)
        (dest / 'composition').mkdir(parents=True)
        (dest / 'composition' / runtime_name).write_bytes(old_runtime_bytes)
        (dest / 'composition/inputs.json').write_text(json.dumps({
            'application': {
                'name': original_app_name,
                'sha256': delivery.digest(original_app_bytes),
                'size': len(original_app_bytes),
            },
            'runtime': {
                'name': runtime_name,
                'sha256': delivery.digest(old_runtime_bytes),
                'size': len(old_runtime_bytes),
                'inputSha256': selected.plan['targets'][target]['runtimeInputSha256'],
            },
        }))
        return dest

    observed = {}

    def publish(root, repository, tag, revision, dist, **kwargs):
        native_original = kwargs['native_original']
        observed['original_app'] = (native_original / 'composition' / original_app_name).read_bytes()
        return {'published': True, 'advertised': False, 'existingAssetsUnchanged': True}

    monkeypatch.setattr(platform_release, 'publish_composition', publish)

    result = delivery.deliver_target(plan, target, output, root=tmp_path, download_native=fake_download)
    assert result['status'] == 'published' and result['runtimeRebuilt'] is True
    assert original_app_url in fetched_urls
    assert observed['original_app'] == original_app_bytes
