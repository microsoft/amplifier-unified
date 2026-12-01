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


def advertise(root, repository, tag, revision, dist, *, owner, paths):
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
    for path in expanded:
        if path.name not in names:
            raise ValueError('Publication is incomplete; availability remains pending')
        matching_asset(repository, tag, path, assets[names.index(path.name)], owner=owner)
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
