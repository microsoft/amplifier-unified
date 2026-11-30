"""Narrow registry policy for app-owned Core; frozen versions are evidence only."""
from __future__ import annotations

import json
import hashlib
import re
import tomllib
from pathlib import Path
from urllib.parse import unquote, urlsplit

from packaging.requirements import Requirement, InvalidRequirement
from packaging.utils import parse_wheel_filename
from packaging.version import Version

CORE = 'amplifier-core'
INDEX = 'https://pypi.org/simple'
RECEIPT = 'runtime-registry-sources.json'


def version(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d+\.\d+\.\d+', value):
        raise ValueError('The registry component version could not be verified.')
    return tuple(map(int, value.split('.')))


def core_requirements(values):
    result = []
    for value in values:
        requirement = Requirement(value)
        if re.sub(r'[-_.]+', '-', requirement.name).lower() == CORE:
            result.append(requirement)
    return result


def open_policy(content):
    """Only the shipped wheel-only PyPI policy, never a user pin or source."""
    try:
        data = tomllib.loads(content.decode())
        uv = data.get('tool', {}).get('uv', {})
        requirements = core_requirements(data.get('project', {}).get('dependencies', []))
        if len(requirements) != 1:
            return None
        requirement = requirements[0]
        bounds = list(requirement.specifier)
        extra_groups = [*data.get('dependency-groups', {}).values(),
                        *data.get('project', {}).get('optional-dependencies', {}).values(),
                        uv.get('dev-dependencies', [])]
        if any(core_requirements([value for value in group if isinstance(value, str)]) for group in extra_groups):
            return None
        if (requirement.url or requirement.marker or requirement.extras or len(bounds) != 1
                or bounds[0].operator != '>=' or CORE not in uv.get('no-build-package', [])
                or any(re.sub(r'[-_.]+', '-', name).lower() == CORE for name in uv.get('sources', {}))
                or core_requirements(uv.get('override-dependencies', []))
                or core_requirements(uv.get('constraint-dependencies', []))
                or uv.get('index') != [{'url': INDEX, 'default': True}]
                or any(key in uv for key in ('index-url', 'extra-index-url', 'find-links',
                                             'no-index', 'index-strategy'))):
            return None
        version(bounds[0].version)
        return bounds[0].version
    except (ValueError, KeyError, TypeError, InvalidRequirement):
        return None


def _core_lock(path):
    path = Path(path)
    if not path.is_file():
        return None
    rows = [row for row in tomllib.loads(path.read_text()).get('package', []) if row.get('name') == CORE]
    if len(rows) != 1:
        return None
    version(rows[0].get('version'))
    return rows[0]


def _artifacts(values, expected_version):
    """Validate the official artifact authority carried from a recorded generation."""
    result = {}
    for row in values:
        parsed = urlsplit(row['url'])
        filename = unquote(parsed.path.rsplit('/', 1)[-1])
        if (parsed.scheme != 'https' or parsed.hostname != 'files.pythonhosted.org'
                or parsed.username or parsed.password or parsed.port is not None
                or parsed.query or parsed.fragment or '/' in filename or '\\' in filename
                or row.get('filename') != filename
                or not re.fullmatch('[a-f0-9]{64}', row.get('sha256', ''))):
            raise ValueError('Core artifact authority is not an exact official wheel.')
        name, wheel_version, _, _ = parse_wheel_filename(filename)
        if name != CORE or wheel_version != Version(expected_version):
            raise ValueError('Core artifact identity differs from its registry version.')
        if filename in result and result[filename] != row:
            raise ValueError('Core artifact authority contains conflicting wheels.')
        result[filename] = row
    return result


def _recorded_artifacts(receipt, expected_version):
    """Only prior accepted receipts supply local transport authority, never its candidate lock."""
    row = _core_lock(Path(receipt) / 'runtime.lock')
    if not row or row['version'] != expected_version:
        return []
    if row.get('source') == {'registry': INDEX}:
        values = [{'filename': unquote(urlsplit(wheel['url']).path.rsplit('/', 1)[-1]),
                   'url': wheel['url'], 'sha256': wheel.get('hash', '').removeprefix('sha256:')}
                  for wheel in row.get('wheels', [])]
    else:
        path = Path(receipt) / RECEIPT
        policy = json.loads(path.read_text()).get(CORE, {}) if path.is_file() else {}
        if policy.get('version') != expected_version or policy.get('registry') != INDEX:
            return []
        values = policy.get('officialArtifacts', [])
    return list(_artifacts(values, expected_version).values())


def _ordinary_path(path):
    # Keep directory aliases/reparse points out of artifact provenance. The
    # actual wheel bytes, not this pathname, remain the authority.
    return '..' not in path.parts and all(not p.is_symlink() and not getattr(p, 'is_junction', lambda: False)()
               for p in (path, *path.parents))


def registry_lock(project, *, official_artifacts=()):
    row = _core_lock(Path(project) / 'uv.lock')
    if not row:
        return None
    if row.get('source') == {'registry': INDEX}:
        return {'version': row['version'], 'registry': INDEX}
    source = row.get('source', {})
    if set(source) != {'registry'} or not isinstance(source['registry'], str):
        return None
    root = Path(source['registry'])
    trusted = _artifacts(official_artifacts, row['version'])
    if not trusted or not root.is_absolute() or not _ordinary_path(root) or not root.is_dir():
        return None
    wheels = row.get('wheels', [])
    if not wheels or row.get('sdist'):
        return None
    for wheel in wheels:
        if set(wheel) != {'path'} or not isinstance(wheel['path'], str):
            return None
        path = Path(wheel['path'])
        if (not path.is_absolute() or path.parent != root or not _ordinary_path(path)
                or not path.is_file() or path.name not in trusted):
            return None
        with path.open('rb') as stream:
            actual = hashlib.file_digest(stream, 'sha256').hexdigest()
        if actual != trusted[path.name]['sha256']:
            return None
    return {'version': row['version'], 'registry': INDEX}


def managed_source(project, receipt, baseline, graph, current_manifest):
    """Require base policy, resolver identity, and actual installed agreement."""
    separate_config = Path(project) / 'uv.toml'
    if separate_config.exists() or separate_config.is_symlink():
        return None  # A separate resolver policy is not represented by our manifest receipt.
    minimum = open_policy(baseline)
    if minimum is None or open_policy(current_manifest) is None:
        return None
    rows = [row for row in graph if row.get('name') == CORE]
    if len(rows) != 1:
        return None
    record = rows[0]
    if record.get('directUrl') or record.get('path') or record.get('cacheSource'):
        return None
    artifacts = _recorded_artifacts(receipt, record.get('version'))
    locked = registry_lock(project, official_artifacts=artifacts)
    if not locked or locked['version'] != record.get('version') or version(record['version']) < version(minimum):
        return None
    receipt = Path(receipt)
    expected_manifest = receipt / 'runtime.toml'
    expected_manifest = expected_manifest.read_bytes() if expected_manifest.exists() else baseline
    actual_manifest = Path(project) / 'pyproject.toml'
    if not actual_manifest.is_file() or actual_manifest.read_bytes() != expected_manifest:
        return None
    installed = receipt / 'runtime-installed.json'
    if installed.exists():
        saved = [row for row in json.loads(installed.read_text()) if row.get('name') == CORE]
        if saved != rows:
            return None
    return {'current': record['version'], 'registry': INDEX, 'registryManaged': True,
            'provenance': 'app-managed PyPI wheel', 'minimumVersion': open_policy(current_manifest),
            **({'officialArtifacts': artifacts} if artifacts else {})}


async def check(row):
    from .app_component_graph import index_latest
    from .update_checks import index_latest as cached_index
    latest = await cached_index(CORE, lambda: index_latest(CORE))
    newest, current = version(latest), version(row.get('current'))
    if newest < version(row['minimumVersion']):
        raise ValueError('No published Core release satisfies the app requirement.')
    row.update(latest=latest, status='update' if newest > current else 'current')


def prepare_manifest(content, observed, selected):
    """Pin one candidate's checked Core version; preserve unrelated-tier Core."""
    managed = next((row for row in observed if row.get('package') == CORE and row.get('registryManaged')), None)
    chosen = next((row for row in selected if row.get('package') == CORE and row.get('registryManaged')), None)
    if chosen and (not managed or any(chosen.get(key) != managed.get(key)
                      for key in ('current', 'registry', 'minimumVersion'))):
        raise ValueError('Core changed since checking; check for updates again.')
    if not managed:
        return content, {}
    minimum = open_policy(content)
    if minimum is None:
        raise ValueError('The app-managed Core policy changed before preparation.')
    current = version(managed['current'])
    target = chosen.get('latest') if chosen and chosen.get('status') == 'update' else managed['current']
    if version(target) < current or version(target) < version(minimum):
        raise ValueError('The checked Core release is older than the current policy.')
    data = tomllib.loads(content.decode())
    uv = data['tool']['uv']
    uv.setdefault('override-dependencies', []).append(CORE + '==' + target)
    from .runtime_environment import toml_value
    generated = ('# Isolated candidate; its registry versions were checked before preparation.\n' +
                 '\n'.join(json.dumps(key) + ' = ' + toml_value(value) for key, value in data.items()) + '\n').encode()
    artifacts = list(_artifacts(managed.get('officialArtifacts', []), target).values()) if target == managed['current'] else []
    return generated, {CORE: {'version': target, 'registry': INDEX,
                             **({'officialArtifacts': artifacts} if artifacts else {})}}


def verify_candidate(project, expected, *, graph=None):
    """No direct/local substitution or version movement can cross qualification."""
    if not expected:
        return
    if (set(expected) != {CORE} or expected[CORE].get('registry') != INDEX
            or set(expected[CORE]) - {'version', 'registry', 'officialArtifacts'}):
        raise ValueError('Unknown registry update policy.')
    version(expected[CORE].get('version'))
    identity = {key: expected[CORE][key] for key in ('version', 'registry')}
    if registry_lock(project, official_artifacts=expected[CORE].get('officialArtifacts', [])) != identity:
        raise ValueError('The resolved Core wheel differs from its checked registry version.')
    if graph is not None:
        records = [row for row in graph if row.get('name') == CORE]
        if (len(records) != 1 or records[0].get('version') != expected[CORE]['version']
                or any(records[0].get(key) for key in ('directUrl', 'path', 'cacheSource'))):
            raise ValueError('The installed Core wheel differs from its checked registry version.')
