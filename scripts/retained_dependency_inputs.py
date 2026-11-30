"""Add original registry wheels from a retained universal lock to a delivery.

This producer helper does not install packages or edit the lock. A package which
has no wheel for this builder contributes an original wheel for resolver metadata
only; the later native no-index lock and sync remain the qualification owner.
"""
from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import tempfile
from urllib.parse import unquote, urlencode, urlsplit
from urllib.request import urlopen

from packaging.utils import canonicalize_name, parse_wheel_filename

import materialize_consumer_inputs as native


def _relative(value: str) -> Path:
    if (not isinstance(value, str) or not value or '\\' in value or ':' in value
            or value.startswith('/') or any(p in {'', '.', '..'} for p in value.split('/'))):
        raise ValueError('Retained source paths must be ordinary relative paths')
    return Path(*PurePosixPath(value).parts)


def backend_source_records(lock: dict, bindings: list[dict], project: Path,
                           checkout_cache: Path) -> list[dict]:
    """Expose exact original Git declarations to the existing backend collector."""
    bound = {}
    for row in bindings:
        key = (canonicalize_name(row['package']), row['version'], row['directory'])
        if key in bound:
            raise ValueError('Duplicate retained package source binding')
        bound[key] = row
    project = Path(project).resolve()
    records, verified = {}, set()
    for package in lock['package']:
        source = package['source']
        if set(source) == {'registry'} or source == {'virtual': '.'}:
            continue
        if set(source) == {'git'}:
            spec = native.git_spec(source['git'])
            checkout = native.acquire_checkout(spec['url'], spec['revision'], Path(checkout_cache))
        elif set(source) == {'directory'}:
            key = (canonicalize_name(package['name']), package['version'], source['directory'])
            if key not in bound:
                raise ValueError('Retained directory package has no exact source binding')
            row = bound[key]
            relative = _relative(row['checkout'])
            sub = _relative(row['subdirectory']) if row['subdirectory'] else Path()
            if _relative(source['directory']) != relative / sub:
                raise ValueError('Retained package differs from its bound checkout/subdirectory')
            spec = native.git_spec(row['repository'] + ('?' + urlencode({'subdirectory': row['subdirectory']})
                                                       if row['subdirectory'] else '') + '#' + row['revision'])
            checkout = project / relative
            if not checkout.resolve().is_relative_to(project):
                raise ValueError('Retained checkout escaped its project')
        else:
            raise ValueError('Unsupported non-registry retained package source')
        checkout = Path(checkout)
        if checkout.is_symlink() or not checkout.is_dir():
            raise ValueError('Exact source checkout is unavailable')
        identity = (str(checkout.resolve()), spec['url'], spec['revision'])
        if identity not in verified:
            def git(*args):
                return subprocess.check_output(['git', '-C', str(checkout), *args],
                    text=True, env=native.build_environment()).strip()
            if (git('rev-parse', 'HEAD') != spec['revision']
                    or git('config', '--local', '--no-includes', '--get', 'remote.origin.url').removesuffix('.git') != spec['url'].removesuffix('.git')
                    or git('status', '--porcelain', '--untracked-files=no')):
                raise ValueError('Retained source checkout differs from its original Git identity')
            verified.add(identity)
        path = spec['subdirectory'] or '.'
        declaration = checkout / path / 'pyproject.toml'
        if (not declaration.resolve().is_relative_to(checkout.resolve())
                or declaration.is_symlink() or not declaration.is_file()):
            raise ValueError('Exact original package build declaration is unavailable')
        record = records.setdefault(identity, {'uri': 'git+' + spec['url'] + '@' + spec['revision'],
            'revision': spec['revision'], 'checkout': str(checkout.resolve()), 'packages': []})
        item = {'path': path, 'extras': []}
        if item not in record['packages']:
            record['packages'].append(item)
    return list(records.values())


def registry_wheel_plan(lock: dict) -> list[dict]:
    """Select one hash-bound original wheel per registry row, without filtering markers."""
    packages = lock.get('package')
    if not isinstance(packages, list):
        raise ValueError('A resolved lock package list is required')
    target_tags = tuple(native.sys_tags())
    planned, filenames = [], {}
    for package in packages:
        if not isinstance(package, dict) or not isinstance(package.get('source'), dict):
            raise ValueError('Every locked package needs a source')
        if 'registry' not in package['source']:
            continue
        # Use the canonical selector to validate every URL, locked digest and
        # filename identity even when none of the wheels matches this machine.
        all_tags = set()
        for row in package.get('wheels', []):
            filename = unquote(urlsplit(row['url']).path.rsplit('/', 1)[-1])
            all_tags.update(parse_wheel_filename(filename)[3])
        if not all_tags:
            raise ValueError('Retained registry package has no original locked wheel: ' + package['name'])
        fallback = native.native_wheel(package, tags=sorted(all_tags, key=str))
        compatible = not all_tags.isdisjoint(target_tags)
        filename, locked = native.native_wheel(package, tags=target_tags) if compatible else fallback
        digest = locked['hash'][7:]
        if filename in filenames and filenames[filename] != digest:
            raise ValueError('Conflicting original lock hashes for wheel: ' + filename)
        filenames[filename] = digest
        planned.append({'package': package['name'], 'version': package['version'],
                        'filename': filename, 'sha256': digest, 'url': locked['url'],
                        'role': 'native' if compatible else 'resolver-metadata',
                        'tags': sorted(map(str, parse_wheel_filename(filename)[3])),
                        '_package': package})
    return planned


def _verify(path: Path, row: dict) -> None:
    if path.is_symlink() or not path.is_file() or native.sha256(path) != row['sha256']:
        raise ValueError('Delivery wheel differs from retained lock: ' + row['filename'])
    wheel = native.read_wheel(path)
    name, version, _, _ = parse_wheel_filename(row['filename'])
    if wheel.name != name or wheel.version != version or wheel.sha256 != row['sha256']:
        raise ValueError('Retained wheel metadata differs from its locked identity')


def _metadata_wheel(row: dict, destination: Path, cache: Path | None) -> None:
    cached = cache / row['filename'] if cache is not None else None
    if cached is not None and (cached.exists() or cached.is_symlink()):
        _verify(cached, row)
        shutil.copyfile(cached, destination)
    else:
        with urlopen(row['url'], timeout=120) as response, destination.open('xb') as stream:
            shutil.copyfileobj(response, stream)


def merge_registry_wheels(lock: dict, output: Path, cache: Path | None = None) -> list[dict]:
    """Merge into an existing owned delivery, never replacing a different wheel.

    All selections are validated before acquisition. Each new file is verified
    before exclusive publication; existing files must match both hash and actual
    wheel metadata. Temporary downloads are removed on success or failure.
    """
    plan = registry_wheel_plan(lock)
    output = Path(output)
    cache = Path(cache) if cache is not None else None
    if output.is_symlink() or not output.is_dir():
        raise ValueError('An existing ordinary delivery wheel directory is required')
    for row in plan:
        destination = output / row['filename']
        if destination.exists() or destination.is_symlink():
            _verify(destination, row)
    receipts = []
    for row in plan:
        destination = output / row['filename']
        reused = destination.exists() or destination.is_symlink()
        if not reused:
            with tempfile.TemporaryDirectory(prefix='.retained-wheel-', dir=output) as temporary:
                stage = Path(temporary)
                staged = stage / row['filename']
                if row['role'] == 'native':
                    native.download_wheel(row['_package'], stage, cache)
                else:
                    _metadata_wheel(row, staged, cache)
                _verify(staged, row)
                # Same-filesystem exclusive publication avoids overwriting a
                # concurrent writer, including a same-name symlink.
                try:
                    os.link(staged, destination)
                except FileExistsError:
                    reused = True
        _verify(destination, row)
        receipts.append({key: value for key, value in row.items() if key != '_package'}
                        | {'reused': reused})
    return receipts
