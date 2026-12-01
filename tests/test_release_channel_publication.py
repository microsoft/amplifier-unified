"""Publish originals independently; expose old readers only after the bridge."""
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from amplifier_web import release_channels as channels
from test_release_automation import release, repository, distributions, git
from test_platform_release import channel, platform, publish as publish_platform


@pytest.mark.parametrize('command', ['publish', 'publish-assets'])
@pytest.mark.parametrize('published', [False, True])
def test_channel_publication_and_reentry_never_advertise_or_move_latest(repository, monkeypatch, command, published):
    root = repository
    (root / 'amplifier_web/consumer_composition.py').write_text('# new selected delivery owner\n')
    (root / 'scripts').mkdir()
    (root / 'scripts/platform_release.py').write_text('# selected publication owner\n')
    project = root / 'pyproject.toml'
    project.write_text(project.read_text() + '\n[tool.amplifier.release]\nnative_delivery=true\n'
                       'native_targets=["linux-aarch64"]\nindependent_platforms=true\n')
    git(root, 'add', '.'); git(root, 'commit', '-m', 'selected channel source')
    revision = git(root, 'rev-parse', 'HEAD')
    dist = distributions(root)
    common = dist / 'amplifier-application-1.2.3.zip'
    common.write_bytes(b'common already verified by the package owner')
    (dist / 'SHA256SUMS').write_bytes(b'original checksums')
    monkeypatch.setattr(release, 'verify_dist', lambda *a: None)
    monkeypatch.setattr(release, 'common_application', lambda *a: [common])
    monkeypatch.setattr(release, 'complete_host_assets', lambda *a: [])
    monkeypatch.setattr(release, 'consumer_assets', lambda *a: [])
    monkeypatch.setattr(platform, 'require_bridge', lambda *a, **k: pytest.fail('No bridge read before asset publication'))
    monkeypatch.setattr(platform, 'advertise', lambda *a, **k: pytest.fail('Only explicit advertisement may expose old readers'))
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        if args[:3] == ('git', 'rev-parse', 'HEAD'): return revision
        if args[:2] == ('git', 'ls-remote'): return revision + '\trefs/tags/v1.2.3'
        if args[:3] == ('gh', 'release', 'list'):
            return json.dumps([{'tagName': 'v1.2.3', 'isDraft': False, 'isPrerelease': False}] if published else [])
        return ''
    monkeypatch.setattr(release, 'run', run)
    release.publish(root, 'microsoft/amplifier-unified', 'v1.2.3', revision, dist,
                    assets_only=command == 'publish-assets')
    uploads = [row for row in calls if row[:3] == ('gh', 'release', 'upload')]
    if published:
        assert not uploads and not any(row[:3] == ('gh', 'release', 'edit') for row in calls)
    else:
        assert len(uploads) == 1 and str(common) in uploads[0]
        assert calls[-1][-1] == '--latest=false'
    assert not any('--latest=true' in row for row in calls)


def test_platform_append_cannot_bypass_explicit_channel_advertisement(channel):
    c = channel
    c.root.joinpath('amplifier_web').mkdir()
    c.root.joinpath('amplifier_web/consumer_composition.py').write_text('# selected channel owner')
    c.target('windows-x86_64')
    before = dict(c.old)
    result = publish_platform(c)
    assert result['published'] and not result['advertised']
    assert result['supersededAdvertisementsRemoved'] == [] and c.old == before
    assert not any('/releases/latest' in str(row) for row in c.calls)
    uploads = [row for row in c.calls if row[:3] == ('gh', 'release', 'upload')]
    assert uploads and all(row[3] == 'v2.0.0' for row in uploads)
    c.calls.clear()
    assert publish_platform(c)['published']
    assert not any(row[:3] == ('gh', 'release', 'upload') for row in c.calls)


@pytest.fixture
def transition(tmp_path, monkeypatch):
    root, dist = tmp_path / 'source', tmp_path / 'dist'
    root.mkdir(); dist.mkdir()
    targets = ['darwin-aarch64', 'linux-x86_64', 'windows-x86_64']
    root.joinpath('pyproject.toml').write_text('[tool.amplifier.release]\nnative_delivery=true\n'
        'independent_platforms=true\nnative_targets=' + json.dumps(targets) + '\n')
    source = 'a' * 40
    prefix = 'https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/'
    def artifact(name, raw):
        return {'url': prefix + name, 'size': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()}
    native, hosts, assets, recipes, reads, calls = [], [], {}, {}, [], []
    listing = {'schemaVersion': 1, 'kind': 'amplifier-release-channels',
               'channels': {'recommended': {}, 'preview': {}, 'experimental': {}}}
    for target in targets:
        stem = 'amplifier-unified-1.2.3-' + target
        archive, manifest = dist / (stem + '.zip'), dist / (stem + '.manifest.json')
        archive.write_bytes(b'original full host'); manifest.write_text('{}')
        native += [archive, manifest]
        hosts.append({'target': target, 'archive': archive.name, 'manifest': manifest.name})
        recipe = {'schemaVersion': 1, 'kind': 'amplifier-release', 'version': '1.2.3',
                  'revision': source, 'target': target, 'sequence': 1,
                  'application': artifact('common.zip', b'common'),
                  'runtime': artifact(target + '.zip', b'native'),
                  'manifest': artifact(target + '.json', b'manifest')}
        raw = json.dumps(recipe).encode()
        item = artifact(target + '.recipe.json', raw)
        recipes[item['url']] = raw
        listing['channels']['recommended'][target] = item
        for selected in [item, *(recipe[key] for key in channels.FILES)]:
            name = selected['url'].split('/')[-1]
            assets[name] = {'name': name, 'browser_download_url': selected['url'], 'state': 'uploaded',
                            'digest': 'sha256:' + selected['sha256'], 'size': selected['size']}
    receipt = {'version': '1.2.3', 'source': source, 'hosts': hosts,
               'nativeDelivery': {'kind': 'runtime-update'}}
    dist.joinpath('complete-hosts.json').write_text(json.dumps(receipt))
    def read(url):
        reads.append(url)
        return json.dumps(listing).encode() if url == channels.CATALOG_URL else recipes[url]
    def run(*args, **kwargs):
        calls.append(args)
        if args[:2] == ('git', 'ls-remote'): return source + '\trefs/tags/v1.2.3'
        if args[:2] == ('gh', 'api'):
            return json.dumps({'tag_name': 'v1.2.3', 'draft': False, 'prerelease': False, 'assets': list(assets.values())})
        pytest.fail('No publication/download effect is allowed during transition verification')
    monkeypatch.setattr(channels, 'read_public', read)
    monkeypatch.setattr(release, 'run', run)
    return SimpleNamespace(root=root, dist=dist, source=source, native=native, receipt=receipt,
                           listing=listing, recipes=recipes, assets=assets, calls=calls, reads=reads)


def verify(c):
    return release.require_channel_transition(c.root, 'microsoft/amplifier-unified', 'v1.2.3',
                                              c.source, c.dist, c.native)


def test_transition_captures_catalog_once_and_checks_public_digests_without_payload_downloads(transition):
    c = transition
    verify(c)
    assert c.reads.count(channels.CATALOG_URL) == 1 and len(c.reads) == 4
    assert len(c.calls) == 2  # One immutable source and one reused GitHub inventory.


@pytest.mark.parametrize('damage', ['no-receipt', 'missing-host', 'no-producer', 'composed-host',
                                    'missing-target', 'older-recipe', 'different-source', 'invalid-recipe',
                                    'unavailable', 'changed-digest', 'missing-digest', 'changed-size', 'wrong-url'])
def test_transition_refuses_incomplete_or_unconfirmed_inputs_before_effects(transition, damage):
    c = transition
    record = c.dist / 'complete-hosts.json'
    if damage == 'no-receipt': record.unlink()
    elif damage == 'missing-host':
        c.receipt['hosts'].pop(); record.write_text(json.dumps(c.receipt))
    elif damage == 'no-producer':
        del c.receipt['nativeDelivery']; record.write_text(json.dumps(c.receipt))
    elif damage == 'composed-host': c.native[1].write_text('{"composition": {}}')
    elif damage == 'missing-target': c.listing['channels']['recommended'].pop('linux-x86_64')
    elif damage in {'older-recipe', 'different-source', 'invalid-recipe'}:
        item = c.listing['channels']['recommended']['darwin-aarch64']
        value = json.loads(c.recipes[item['url']])
        if damage == 'older-recipe': value['version'] = '1.2.2'
        elif damage == 'different-source': value['revision'] = 'b' * 40
        else: value['target'] = 'linux-aarch64'
        raw = json.dumps(value).encode(); c.recipes[item['url']] = raw
        item.update(size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
    else:
        asset = c.assets['common.zip']
        if damage == 'unavailable': del c.assets['common.zip']
        elif damage == 'changed-digest': asset['digest'] = 'sha256:' + 'f' * 64
        elif damage == 'missing-digest': del asset['digest']
        elif damage == 'changed-size': asset['size'] += 1
        else: asset['browser_download_url'] += '.other'
    with pytest.raises((ValueError, FileNotFoundError)):
        verify(c)
    assert all(row[:2] in {('git', 'ls-remote'), ('gh', 'api')} for row in c.calls)


def test_explicit_advertise_uses_existing_complete_verifier_then_public_advertisement(transition, monkeypatch):
    c = transition
    c.root.joinpath('amplifier_web').mkdir()
    c.root.joinpath('amplifier_web/consumer_composition.py').write_text('# source')
    original = release.run
    monkeypatch.setattr(release, 'run', lambda *a, **k: c.source if a[:3] == ('git', 'rev-parse', 'HEAD') else original(*a, **k))
    monkeypatch.setattr(release, 'version_at', lambda *a: '1.2.3')
    common = c.dist / 'common.zip'; common.write_bytes(b'original common')
    application = c.dist / 'application.json'; application.write_bytes(b'original application receipt')
    order = []
    monkeypatch.setattr(release, 'common_application', lambda *a: [common])
    monkeypatch.setattr(release, 'complete_host_assets', lambda *a: order.append('verified-original-native-delivery') or c.native)
    monkeypatch.setattr(platform, 'application_asset', lambda *a: [application])
    def advertised(*args, **kwargs):
        order.append('public-advertisement')
        assert kwargs['paths'] == [application, common, *c.native]
        return []
    monkeypatch.setattr(platform, 'advertise', advertised)
    before = {p: p.read_bytes() for p in c.dist.iterdir()}
    result = release.advertise(c.root, 'microsoft/amplifier-unified', 'v1.2.3', c.source, c.dist)
    assert result['advertised'] and result['packageAssetsUnchanged']
    assert order == ['verified-original-native-delivery', 'public-advertisement']
    assert {p: p.read_bytes() for p in c.dist.iterdir()} == before


def test_workflow_selects_asset_publication_from_candidate_source():
    value = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/release.yml').read_text())
    step = next(step for step in value['jobs']['release']['steps'] if '"$operation"' in step.get('run', ''))
    assert 'operation=publish\n' in step['run']
    assert 'if test -f amplifier_web/consumer_composition.py; then operation=publish-assets; fi' in step['run']
    assert 'advertise' not in step['run']
