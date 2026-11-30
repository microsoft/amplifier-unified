"""Immutable readiness records for independently delivered release platforms.

These records select bytes, not execution authority. Tags, payload manifests and
the existing installed-runtime qualification still bind every actual update.
"""
import re

APPLICATION = 'application-delivery.json'
SHA = re.compile(r'[a-f0-9]{64}')
SOURCE = re.compile(r'[a-f0-9]{40}')
TARGETS = frozenset(f'{system}-{arch}' for system in ('darwin', 'linux', 'windows')
                   for arch in ('aarch64', 'x86_64'))


def identity(value, version, source, kind):
    if (not isinstance(value, dict) or value.get('schemaVersion') != 1
            or value.get('kind') != kind or value.get('version') != version
            or value.get('source') != source or not SOURCE.fullmatch(source)):
        raise ValueError('Release readiness differs from its immutable tag')


def application(value, version, source):
    identity(value, version, source, 'independent-application')
    names = {f'amplifier_unified-{version}-py3-none-any.whl', f'amplifier_unified-{version}.tar.gz'}
    assets = value.get('assets')
    if (not isinstance(assets, dict) or set(assets) != names
            or any(not isinstance(v, str) or not SHA.fullmatch(v) for v in assets.values())):
        raise ValueError('Application readiness requires both original distributions')
    return assets[f'amplifier_unified-{version}-py3-none-any.whl']


def platform_name(version, target):
    if not re.fullmatch(r'\d+\.\d+\.\d+', version) or target not in TARGETS:
        raise ValueError('Invalid release platform')
    return f'amplifier-unified-{version}-{target}.delivery.json'


def platform(value, version, source, target, wheel):
    identity(value, version, source, 'platform-release')
    rows = value.get('hosts')
    prefix = f'amplifier-unified-{version}-{target}'
    if (value.get('applicationWheelSha256') != wheel or not isinstance(rows, list)
            or len(rows) != 1 or not isinstance(rows[0], dict)):
        raise ValueError('Platform readiness differs from the original application')
    row = rows[0]
    if (row.get('target') != target or row.get('archive') != prefix + '.zip'
            or row.get('manifest') != prefix + '.manifest.json'
            or any(not isinstance(row.get(k), str) or not SHA.fullmatch(row[k])
                   for k in ('sha256', 'manifestSha256'))):
        raise ValueError('Platform readiness has an invalid payload selection')
    return row


def listed(assets, expected):
    """A ready record cannot advertise files absent from the public release.

    Older GitHub asset metadata omits digest; actual acquisition still verifies
    the selected SHA. When the API supplies a digest it must already agree.
    """
    for name, digest in expected.items():
        rows = [item for item in assets if item['name'] == name]
        if len(rows) != 1:
            raise ValueError('Ready release is missing a unique advertised asset')
        if rows[0].get('digest') not in (None, 'sha256:' + digest):
            raise ValueError('Ready release asset digest differs from its record')


BRIDGE = 'platform-bridge.json'
ADVERTISEMENT = re.compile(r'availability-v(\d+\.\d+\.\d+)-(application|darwin-aarch64|darwin-x86_64|linux-aarch64|linux-x86_64|windows-aarch64|windows-x86_64)\.json')


def bridge(value, version, source):
    identity(value, version, source, 'independent-platform-bridge')
    targets = value.get('targets')
    if (not isinstance(targets, list) or not targets or any(t not in TARGETS for t in targets)
            or len(targets) != len(set(targets))):
        raise ValueError('Invalid compatibility bridge targets')
    return set(targets)


def advertisement_name(version, target):
    name = f'availability-v{version}-{target}.json'
    if not ADVERTISEMENT.fullmatch(name):
        raise ValueError('Invalid release availability advertisement')
    return name


def advertisement(value, version, source, target, bridge):
    identity(value, version, source, 'release-availability')
    advertisement_name(version, target)
    expected = APPLICATION if target == 'application' else platform_name(version, target)
    record = value.get('record')
    if (value.get('bridge') != {'version': bridge['version'], 'source': bridge['source']}
            or value.get('target') != target or not isinstance(record, dict)
            or set(record) != {'name', 'sha256'} or record.get('name') != expected
            or not isinstance(record.get('sha256'), str) or not SHA.fullmatch(record['sha256'])):
        raise ValueError('Availability advertisement differs from its bridge or immutable record')
    return record
