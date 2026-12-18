#!/usr/bin/env python3
"""Acquire one native consumer wheel/source closure from collected, locked inputs.

This is an online release-build operation. It uses ordinary uv locked build
preparation and Foundation's captured choices, then emits the explicit offline
inputs consumed by package_consumer_host.py. Consumers never run this tool.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import zipfile
from urllib.parse import unquote, urlsplit
from urllib.request import urlopen

from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
from collect_consumer_inputs import configuration_coverage, git_spec, sha256, source_parts, validate_configuration
from package_consumer_host import native_target, read_wheel


def build_environment():
    result = {key: value for key, value in os.environ.items()
              if not key.startswith(('UV_', 'PIP_', 'PYTHON', 'GIT_', 'AMPLIFIER_'))
              and key not in {'VIRTUAL_ENV', 'CONDA_PREFIX'}}
    result.update(PYTHONDONTWRITEBYTECODE='1', UV_PYTHON_DOWNLOADS='never',
                  GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT='0')
    return result


def native_source_environment(package):
    """Use static producer crypto libraries when macOS has no locked wheel.

    cryptography's documented static build keeps a consumer independent of the
    release runner's Homebrew installation. Its original wheel/sdist selection
    stays unchanged. The complete Mach-O audit still rejects external imports.
    """
    environment = build_environment()
    if sys.platform != 'darwin' or canonicalize_name(package['name']) != 'cryptography':
        return environment, None
    brew = shutil.which('brew')
    if not brew:
        raise ValueError('Native macOS cryptography source builds need installed static OpenSSL')
    prefix = Path(subprocess.check_output([brew, '--prefix', 'openssl@3'], text=True,
                                         env=environment, timeout=30).strip()).resolve()
    target = native_target()
    architecture = {'darwin-aarch64': 'arm64', 'darwin-x86_64': 'x86_64'}[target]
    libraries = []
    for name in ('libssl.a', 'libcrypto.a'):
        path = prefix / 'lib' / name
        if not path.is_file():
            raise ValueError('The release runner has no static OpenSSL archive: ' + name)
        # -verify_arch consumes all following arguments as architecture names.
        subprocess.run(['/usr/bin/lipo', str(path), '-verify_arch', architecture],
                       env=environment, check=True, stdout=sys.stderr)
        libraries.append({'name': name, 'sha256': sha256(path), 'architecture': architecture})
    environment.update(OPENSSL_STATIC='1', OPENSSL_DIR=str(prefix))
    return environment, {'kind': 'macos-static-openssl', 'target': target,
                         'formula': 'openssl@3', 'libraries': libraries}


def native_wheel(package, tags=None):
    ranks = {tag: index for index, tag in enumerate(tags or sys_tags())}
    compatible = []
    for row in package.get('wheels', []):
        parsed = urlsplit(row['url'])
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError('Wheel acquisition needs a credential-free HTTPS artifact URL')
        filename = unquote(parsed.path.rsplit('/', 1)[-1])
        if '/' in filename or '\\' in filename:
            raise ValueError('Invalid wheel filename')
        name, version, _build, wheel_tags = parse_wheel_filename(filename)
        if name != canonicalize_name(package['name']) or version != Version(package['version']):
            raise ValueError('Locked wheel identity differs from its package')
        digest = row.get('hash', '')
        if not re.fullmatch('sha256:[a-f0-9]{64}', digest):
            raise ValueError('Wheel acquisition needs an exact SHA256 lock')
        matches = [ranks[tag] for tag in wheel_tags if tag in ranks]
        if matches:
            compatible.append((min(matches), filename, row))
    if not compatible:
        raise ValueError('No native prebuilt wheel in lock for ' + package['name'])
    return min(compatible, key=lambda row: (row[0], row[1]))[1:]


def download_wheel(package, output, cache=None):
    filename, locked = native_wheel(package)
    destination = output / filename
    expected = locked['hash'][7:]
    cached = Path(cache) / filename if cache else None
    if cached is not None and cached.is_file():
        if cached.is_symlink() or sha256(cached) != expected:
            raise ValueError('Cached wheel differs from lock: ' + filename)
        shutil.copyfile(cached, destination)
    else:
        with urlopen(locked['url'], timeout=120) as response, destination.open('xb') as stream:
            shutil.copyfileobj(response, stream)
        if sha256(destination) != expected:
            destination.unlink()
            raise ValueError('Downloaded wheel differs from lock: ' + filename)
    return {'path': str(destination), 'sha256': expected, 'acquisition': {'url': locked['url'], 'sha256': expected}}


def build_locked_sdist(package, output, uv):
    """Build a missing native wheel from the exact locked source, at build time.

    Registry Core remains wheel-only. Build prerequisites belong to the native
    release runner; the consumer payload receives the resulting wheel's bytes.
    """
    if canonicalize_name(package['name']) == 'amplifier-core':
        raise ValueError('Core requires a published native wheel')
    locked = package.get('sdist', {})
    parsed = urlsplit(locked.get('url', ''))
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.query or parsed.fragment
            or not re.fullmatch('sha256:[a-f0-9]{64}', locked.get('hash', ''))):
        raise ValueError('Native source builds require a credential-free HTTPS sdist with its locked SHA256')
    with tempfile.TemporaryDirectory(prefix='.consumer-native-build-', dir=output.parent) as temporary:
        root = Path(temporary)
        artifact = root / 'source.archive'
        with urlopen(locked['url'], timeout=120) as response, artifact.open('xb') as stream:
            shutil.copyfileobj(response, stream)
        if sha256(artifact) != locked['hash'][7:]:
            raise ValueError('Native source archive differs from lock')
        source = root / 'source'; source.mkdir()
        if tarfile.is_tarfile(artifact):
            with tarfile.open(artifact) as archive:
                if any(not (member.isdir() or member.isfile()) for member in archive.getmembers()):
                    raise ValueError('Native source archive contains links or special files')
                archive.extractall(source, filter='data')
        elif zipfile.is_zipfile(artifact):
            with zipfile.ZipFile(artifact) as archive:
                for member in archive.infolist():
                    path = Path(member.filename)
                    mode = member.external_attr >> 16
                    if (path.is_absolute() or '\\' in member.filename or '..' in path.parts
                            or (mode & 0o170000) not in (0, 0o040000, 0o100000)):
                        raise ValueError('Native source archive contains unsafe paths or links')
                archive.extractall(source)
        else:
            raise ValueError('Unsupported native source archive')
        directories = list(source.iterdir())
        if len(directories) != 1 or not directories[0].is_dir():
            raise ValueError('Native source archive must have one source directory')
        wheel_output = root / 'wheels'
        environment, native_inputs = native_source_environment(package)
        subprocess.run([uv, '--no-config', '--no-python-downloads', 'build', '--wheel', '--no-sources',
                        '--python', sys.executable, '--out-dir', str(wheel_output), str(directories[0])],
                       check=True, cwd=root, env=environment, stdout=sys.stderr)
        wheels = list(wheel_output.glob('*.whl'))
        if len(wheels) != 1:
            raise ValueError('Native source build did not produce exactly one wheel')
        wheel = read_wheel(wheels[0])
        if wheel.name != canonicalize_name(package['name']) or str(wheel.version) != package['version']:
            raise ValueError('Native source wheel does not match its locked identity')
        _name, _version, _build, tags = parse_wheel_filename(wheel.path.name)
        if not tags.intersection(sys_tags()):
            raise ValueError('Native source build produced an incompatible wheel')
        destination = output / wheel.path.name
        if destination.exists():
            raise ValueError('Conflicting native wheel artifact name')
        shutil.copyfile(wheel.path, destination)
    acquisition = {'sdist': locked['url'], 'sha256': locked['hash'][7:],
                   'builtFor': native_target(), 'python': sys.version.split()[0]}
    if native_inputs is not None:
        acquisition['nativeInputs'] = native_inputs
    return {'path': str(destination), 'sha256': sha256(destination), 'acquisition': acquisition}


def registry_input(package, output, uv, cache=None):
    try:
        native_wheel(package)
    except ValueError as error:
        if not str(error).startswith('No native prebuilt wheel in lock for '):
            raise
        return build_locked_sdist(package, output, uv)
    return download_wheel(package, output, cache)


def acquire_checkout(repository, revision, output, *, seed=None):
    """Acquire exact Git content into an owned clean checkout, never a worktree."""
    source_parts('git+' + repository + '@' + revision)
    if not re.fullmatch('[a-f0-9]{40}', revision):
        raise ValueError('Git acquisition requires an exact selected commit')
    identity = hashlib.sha256((repository.removesuffix('.git') + '\n' + revision).encode()).hexdigest()[:24]
    destination = output / identity
    if destination.exists():
        return destination
    env = build_environment()
    destination.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', '--quiet', str(destination)], check=True, env=env)
    source = repository
    if seed is not None:
        seed = Path(seed).resolve()
        head = subprocess.check_output(['git', '-C', str(seed), 'rev-parse', 'HEAD'], env=env, text=True).strip()
        origin = subprocess.check_output(['git', '-C', str(seed), 'config', '--local', '--no-includes', '--get', 'remote.origin.url'], env=env, text=True).strip()
        if head != revision or origin.removesuffix('.git') != repository.removesuffix('.git'):
            raise ValueError('Acquisition seed does not match the selected repository and commit')
        source = seed.as_uri()
    subprocess.run(['git', '-C', str(destination), 'fetch', '--quiet', '--depth=1', source, revision], check=True, env=env)
    subprocess.run(['git', '-C', str(destination), 'checkout', '--quiet', '--detach', revision], check=True, env=env)
    subprocess.run(['git', '-C', str(destination), 'remote', 'add', 'origin', repository], check=True, env=env)
    return destination


@contextmanager
def exported(checkout, revision, parent):
    with tempfile.TemporaryDirectory(prefix='.consumer-wheel-', dir=parent) as temporary:
        destination = Path(temporary)
        with tempfile.TemporaryFile() as stream:
            subprocess.run(['git', '-C', str(checkout), 'archive', revision], stdout=stream,
                           check=True, env=build_environment())
            stream.seek(0)
            with tarfile.open(fileobj=stream) as archive:
                if any(not (member.isdir() or member.isfile()) for member in archive.getmembers()):
                    raise ValueError('Source build contains links or special files')
                archive.extractall(destination, filter='data')
        yield destination


def build_git_wheel(package, checkout, output, uv):
    spec = git_spec(package['source']['git'])
    with exported(checkout, spec['revision'], output.parent) as source:
        # A separate output prevents an old same-version wheel from masquerading
        # as this build's result. Native Core always comes from a registry wheel.
        wheel_output = source / '.wheel-output'
        subprocess.run([uv, '--no-config', '--no-python-downloads', 'build', '--wheel', '--no-sources',
                        '--python', sys.executable, '--out-dir', str(wheel_output), str(source / spec['subdirectory'])],
                       check=True, env=build_environment(), cwd=source, stdout=sys.stderr)
        wheels = list(wheel_output.glob('*.whl'))
        if len(wheels) != 1:
            raise ValueError('Git build did not produce exactly one wheel')
        wheel = read_wheel(wheels[0])
        if wheel.name != canonicalize_name(package['name']) or str(wheel.version) != package['version']:
            raise ValueError('Git wheel does not match selected lock identity')
        destination = output / wheel.path.name
        if destination.exists():
            raise ValueError('Conflicting wheel artifact name')
        shutil.copyfile(wheel.path, destination)
    return {'path': str(destination), 'sha256': sha256(destination), 'revision': spec['revision'],
            'repository': spec['url'], 'subdirectory': spec['subdirectory'], 'checkout': str(checkout),
            'acquisition': {'git': package['source']['git']}}


def select_packages(lock, installed, *, app_wheel):
    selected = []
    for record in installed:
        name = canonicalize_name(record['name'])
        if name == 'amplifier-unified':
            if record['version'] != str(read_wheel(app_wheel).version):
                raise ValueError('Build environment contains another application version')
            continue
        matches = [row for row in lock['package'] if canonicalize_name(row['name']) == name and row['version'] == record['version']]
        if len(matches) != 1:
            raise ValueError('Installed build package has ambiguous or missing lock identity: ' + name)
        row = matches[0]
        if 'git' in row['source']:
            spec = git_spec(row['source']['git'])
            direct = record.get('direct_url') or {}
            if (direct.get('url', '').removesuffix('.git') != spec['url'].removesuffix('.git')
                    or direct.get('vcs_info', {}).get('commit_id') != spec['revision']):
                raise ValueError('Build interpreter Git provenance differs from lock: ' + name)
        elif set(row['source']) != {'registry'}:
            raise ValueError('Unexpected local or unrecorded package in build environment: ' + name)
        selected.append(row)
    return selected


def binding_inputs(collection, receipts, wheels, roots, checkouts):
    bindings, sources = {}, {}
    if 'configuration' in collection:
        configuration = validate_configuration(collection['configuration'])
        if configuration['profiles'] != collection['profiles']:
            raise ValueError('Collected configuration and profile selection differ')
        configuration_coverage(configuration, collection['authored_sources'], collection['packages'],
                               collection['app_behaviors'])
        observed = {row['uri']: row for row in collection['authored_sources']}
        for declaration in configuration['providers']:
            uri = declaration['source']
            _base, repo, _ref, sub = source_parts(uri)
            revision = observed[uri]['revision']
            row = receipts.get(canonicalize_name('amplifier-module-' + declaration['module']), {})
            if (row.get('revision') != revision or row.get('repository', '').removesuffix('.git') != repo.removesuffix('.git')
                    or row.get('subdirectory') != sub):
                raise ValueError('Declared provider has no materialized exact wheel: ' + declaration['module'])
    observed = {row['uri']: row for row in collection['authored_sources']}
    for alias in collection.get('provider_aliases', []):
        uri, name = alias['uri'], canonicalize_name('amplifier-module-' + alias['module'])
        row = receipts.get(name, {})
        _base, repo, _ref, sub = source_parts(uri)
        if (collection['provider_catalog'].get(alias['module']) != uri or alias['package'] != name
                or alias['repository'] != repo or alias['subdirectory'] != sub
                or observed.get(uri, {}).get('revision') != alias['revision']
                or row.get('revision') != alias['revision']
                or row.get('repository', '').removesuffix('.git') != repo.removesuffix('.git')
                or row.get('subdirectory') != sub):
            raise ValueError('Catalog provider alias differs from its collected source and exact wheel')
    by_repo = {}
    for name, row in receipts.items():
        if row.get('revision'):
            key = row['repository'].removesuffix('.git'), row['revision']
            by_repo.setdefault(key, []).append((name, row))

    def source(uri, revision):
        base, repository, ref, sub = source_parts(uri)
        if ref and re.fullmatch('[a-f0-9]{40}', ref) and ref != revision:
            raise ValueError('Selection changes an authored immutable commit')
        key = repository.removesuffix('.git'), revision
        checkout = checkouts[key]
        if base in sources and sources[base]['revision'] != revision:
            raise ValueError('Conflicting exact selection for authored selector')
        packages = [{'path': row['subdirectory'] or '.', 'extras': []} for _name, row in by_repo.get(key, [])]
        sources[base] = {'uri': base, 'revision': revision, 'checkout': str(checkout), 'packages': packages}
        for _name, row in by_repo.get(key, []):
            package_uri = base + ('#subdirectory=' + row['subdirectory'] if row['subdirectory'] else '')
            bindings[package_uri] = {'wheel_sha256': row['sha256'], 'resolved_commit': revision}

    for observed in collection['authored_sources']:
        source(observed['uri'], observed['revision'])
    for row in receipts.values():
        if row.get('revision'):
            source('git+' + row['repository'] + '@' + row['revision'], row['revision'])
    # These aliases are actual authored requirements, not guessed default refs.
    requirements = [*roots, *(requirement for wheel in wheels for requirement in wheel.requirements)]
    for req in requirements:
        if not req.url:
            continue
        row = receipts.get(canonicalize_name(req.name))
        if not row and req.marker is not None and not req.marker.evaluate({'extra': ''}):
            continue  # Unselected extra or another platform has no installed wheel.
        if not row or not row.get('revision'):
            raise ValueError('Direct requirement has no exact Git wheel input: ' + req.name)
        _base, repo, _ref, sub = source_parts(req.url)
        if repo.removesuffix('.git') != row['repository'].removesuffix('.git') or sub != row['subdirectory']:
            raise ValueError('Direct requirement and selected wheel originate in different packages')
        source(req.url, row['revision'])
    return bindings, {'schema_version': 1, 'profiles': collection['profiles'], 'sources': list(sources.values())}


def _run_uv_with_retry(cmd, *, cwd, env, attempts=3, backoff=5.0, sleep=time.sleep):
    """Run an online uv lock/sync command with bounded retries for transient network/git blips."""
    for attempt in range(1, max(1, attempts) + 1):
        try:
            return subprocess.run(cmd, check=True, cwd=cwd, env=env, stdout=sys.stderr)
        except subprocess.CalledProcessError:
            if attempt >= max(1, attempts):
                raise
            sleep(backoff * (2 ** (attempt - 1)))


def materialize(*, project, output, uv='uv', wheel_cache=None, resolve=False):
    from packaging.requirements import Requirement
    project, output = Path(project).resolve(), Path(output).resolve()
    selection = json.loads((project / 'consumer-inputs.json').read_bytes())
    collection_path = Path(selection['collection'])
    if sha256(collection_path) != selection['collection_sha256'] or sha256(project / 'pyproject.toml') != selection['project_sha256']:
        raise ValueError('Recorded collection or build project changed')
    collection = json.loads(collection_path.read_bytes())
    if collection['target'] != native_target() or sys.version_info[:2] != (3, 13):
        raise ValueError('Materialize on the native target with Python 3.13')
    app = Path(collection['app']['wheel'])
    if sha256(app) != collection['app']['wheel_sha256']:
        raise ValueError('Collected application wheel changed')
    if output.exists():
        raise ValueError('Materialization output must be new')
    tool = shutil.which(uv)
    if tool is None:
        raise ValueError('The release builder requires uv')
    command = [tool, '--no-config', '--no-python-downloads']
    if resolve:
        _run_uv_with_retry([*command, 'lock', '--project', str(project), '--python', sys.executable],
                           cwd=project, env=build_environment())
    locked_digest = sha256(project / 'uv.lock')
    locked = tomllib.loads((project / 'uv.lock').read_text())
    _run_uv_with_retry([*command, 'sync', '--locked', '--no-dev', '--no-install-project', '--no-editable',
                        '--no-build-package', 'amplifier-core', '--project', str(project), '--python', sys.executable],
                       cwd=project, env=build_environment())
    if sha256(project / 'uv.lock') != locked_digest:
        raise ValueError('Locked preparation changed the resolution')
    python = project / ('.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python')
    probe = '''import importlib.metadata,json
rows=[]
for d in importlib.metadata.distributions():
 raw=d.read_text('direct_url.json')
 rows.append({'name':d.metadata['Name'],'version':d.version,'direct_url':json.loads(raw) if raw else None})
print(json.dumps(rows))'''
    installed = json.loads(subprocess.check_output([str(python), '-B', '-I', '-c', probe], env=build_environment(), text=True))
    lock = tomllib.loads((project / 'uv.lock').read_text())
    packages = select_packages(lock, installed, app_wheel=app)
    output.mkdir(parents=True)
    wheelhouse, source_dir = output / 'wheelhouse', output / 'sources'
    wheelhouse.mkdir(); source_dir.mkdir()
    receipts, checkouts = {}, {}
    observed = collection['authored_sources']

    def checkout(repository, revision):
        key = repository.removesuffix('.git'), revision
        if key not in checkouts:
            seed = next((row['checkout'] for row in observed
                         if source_parts(row['uri'])[1].removesuffix('.git') == key[0] and row['revision'] == revision), None)
            checkouts[key] = acquire_checkout(repository, revision, source_dir, seed=seed)
        return checkouts[key]

    for package in packages:
        name = canonicalize_name(package['name'])
        if 'registry' in package['source']:
            receipts[name] = registry_input(package, wheelhouse, tool, wheel_cache)
        else:
            spec = git_spec(package['source']['git'])
            receipts[name] = build_git_wheel(package, checkout(spec['url'], spec['revision']), wheelhouse, tool)
    for row in observed:
        checkout(source_parts(row['uri'])[1], row['revision'])
    roots = [Requirement(value) for value in collection['runtime_roots']]
    wheels = [read_wheel(Path(row['path'])) for row in receipts.values()]
    wheels.append(read_wheel(app))
    bindings, sources = binding_inputs(collection, receipts, wheels, roots, checkouts)
    (output / 'source-bindings.json').write_text(json.dumps(bindings, indent=2) + '\n')
    (output / 'runtime-sources.json').write_text(json.dumps(sources, indent=2) + '\n')
    (output / 'runtime-roots.txt').write_text('\n'.join(collection['runtime_roots']) + '\n')
    (output / 'wheel-receipts.json').write_text(json.dumps(receipts, indent=2) + '\n')
    receipt = {'schema_version': 1, 'app': collection['app'], 'target': collection['target'],
               'collection_sha256': selection['collection_sha256'], 'lock_sha256': locked_digest,
               'source_overrides': collection['source_overrides'], 'distributions': len(wheels),
               'files': {name: sha256(output / name) for name in ('source-bindings.json', 'runtime-sources.json', 'runtime-roots.txt', 'wheel-receipts.json')}}
    if 'configuration' in collection:
        receipt['configuration'] = validate_configuration(collection['configuration'])
    shutil.copyfile(project / 'uv.lock', output / 'uv.lock')
    (output / 'materialization.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--uv', default='uv')
    parser.add_argument('--wheel-cache', type=Path, help='Reuse only wheel bytes matching the selected lock hash')
    parser.add_argument('--resolve', action='store_true', help='Explicitly resolve the generated project before locked preparation')
    result = materialize(**vars(parser.parse_args()))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
