"""Freeze a freshly prepared worker graph; never refresh a recorded generation."""
from __future__ import annotations

import importlib.metadata
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
from urllib.parse import urlsplit, urlunsplit

from . import runtime_environment as environments


class RuntimeDependencyError(RuntimeError):
    """The selected worker lacks an API required by the installed application."""


def require_session_api():
    """Check the loaded worker, without installing or changing its generation."""
    from importlib import import_module

    activation_module = 'amplifier_foundation.session.activation'
    transcript_module = 'amplifier_foundation.session.transcript_guard'
    store_module = 'amplifier_foundation.session.shared_state'
    message = ('This conversation setup needs an included-component update. '
               'Open Settings > Updates and install the included updates, then retry. '
               'The saved runtime and conversation have not been changed.')
    try:
        activation = import_module(activation_module)
        transcript = import_module(transcript_module)
        shared_state = import_module(store_module)
    except ModuleNotFoundError as error:
        if error.name not in {'amplifier_foundation', 'amplifier_foundation.session',
                              activation_module, transcript_module, store_module}:
            raise
        raise RuntimeDependencyError(message) from error
    gate = getattr(activation, 'ActivationGate', None)
    guard = getattr(transcript, 'NativeTranscriptGuard', None)
    conflict = getattr(transcript, 'NativeTranscriptConflict', None)
    store = getattr(shared_state, 'SharedSessionStore', None)
    if not (isinstance(gate, type) and isinstance(guard, type) and isinstance(conflict, type)
            and isinstance(store, type)
            and inspect.iscoroutinefunction(getattr(store, 'acquire_async', None))):
        raise RuntimeDependencyError(message)


def _file_url_path(parsed):
    """Decode a file URL with native drive/authority rules, not URI path rules."""
    from urllib.request import url2pathname
    authority = '//' + parsed.netloc if parsed.netloc and parsed.netloc.lower() != 'localhost' else ''
    return Path(url2pathname(authority + parsed.path))


def _installed_git_environment():
    """Keep native metadata reads under the existing child-only Git policy."""
    if sys.platform == 'win32':
        from .reset import repository_environment
        return repository_environment()
    return None


def _installed_checkout_environment(root, env):
    """Keep checkout EOL interpretation in anonymous local metadata reads.

    Anonymous downloads must not inherit personal auth, rewrites or includes.
    A local status read still needs the checkout's ordinary core.autocrlf
    value. Read only that scalar, without includes, and pass only its validated
    value to the already isolated metadata child. Never change Git configuration
    or pass personal configuration to fetching/installing sources. The updater
    may carry this same validated scalar as an explicit option for a guarded
    local checkout/restore inside its unpublished candidate, never for fetch.
    """
    if sys.platform != 'win32' or not env or env.get('AMPLIFIER_GITHUB_ACCESS') != 'anonymous':
        return env
    lookup = {key: value for key, value in env.items() if not key.startswith('GIT_CONFIG_')}
    result = subprocess.run(
        ['git', '--no-optional-locks', 'config', '--no-includes', '--get', 'core.autocrlf'],
        cwd=root, env=lookup, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    if result.returncode == 1 and not result.stdout:
        return env  # Unset remains Git's default, not an invented Windows policy.
    if result.returncode != 0:
        raise ValueError('Cannot read the checkout line-ending policy')
    value = result.stdout.strip().lower()
    if value not in {b'true', b'false', b'input'}:
        raise ValueError('Unsupported checkout line-ending policy')
    child = dict(env)
    count = int(child.get('GIT_CONFIG_COUNT', '0'))
    child[f'GIT_CONFIG_KEY_{count}'] = 'core.autocrlf'
    child[f'GIT_CONFIG_VALUE_{count}'] = value.decode('ascii')
    child['GIT_CONFIG_COUNT'] = str(count + 1)
    return child


def _installed_checkout_dirty(root, env):
    # A no-optional-locks status can retain a stat-only "modified" entry after
    # changing EOL interpretation. Compare both index/worktree and HEAD/index;
    # do not refresh/write the index or hide a staged edit restored in the tree.
    for cached in (False, True):
        result = subprocess.run(
            ['git', '--no-optional-locks', 'diff', '--quiet', '--no-ext-diff',
             '--no-textconv', *(['--cached'] if cached else []), '--'],
            cwd=root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        if result.returncode == 1:
            return True
        if result.returncode != 0:
            raise ValueError('Cannot verify the checkout content')
    return False


def _cache_subdirectory(path, root):
    """A Git requirement uses URI separators, not the host filesystem spelling."""
    return path.relative_to(root).as_posix()


def _installed_checkout_status(root, env):
    command = ['git', '--no-optional-locks', 'status', '--porcelain=v2', '-z',
               '--branch', '--untracked-files=no']
    options = {'cwd': root, 'env': env, 'creationflags': getattr(subprocess, 'CREATE_NO_WINDOW', 0)}
    try:
        status = subprocess.check_output([*command, '--no-ahead-behind'], **options)
    except subprocess.CalledProcessError as error:
        if error.returncode != 129:
            raise
        # Git 2.15/2.16 support no-optional-locks and porcelain v2, but lack
        # this switch. Their upstream count is irrelevant to the witness.
        status = subprocess.check_output(command, **options)

    # With -z, a rename's second pathname is an arbitrary standalone record.
    # Only leading header records can supply the object ID.
    revision = None
    pos = 0
    while status.startswith(b'# ', pos):
        end = status.index(b'\0', pos)
        if status.startswith(b'# branch.oid ', pos):
            oid = status[pos + len(b'# branch.oid '):end]
            if (revision is not None or not oid.strip(b'0')
                    or not re.fullmatch(rb'[0-9a-f]{40}(?:[0-9a-f]{24})?', oid)):
                raise ValueError('Installed checkout has no valid HEAD commit')
            revision = oid.decode('ascii')
        pos = end + 1
    if revision is None:
        raise ValueError('Installed checkout has no HEAD commit')
    return revision, pos < len(status)


def _installed_root(root, git_env):
    """Read one fresh checkout witness with the existing local Git policy."""
    data = json.loads((root / '.amplifier_cache_meta.json').read_text())
    checkout_env = _installed_checkout_environment(root, git_env)
    revision, dirty = _installed_checkout_status(root, checkout_env)
    if dirty and checkout_env is not git_env:
        dirty = _installed_checkout_dirty(root, checkout_env)
    tracked = subprocess.check_output(['git', 'ls-files', '-z'], cwd=root, env=checkout_env,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).split(b'\0')
    tree = hashlib.sha256()
    for raw in sorted(item for item in tracked if item):
        file = root / raw.decode()
        tree.update(raw + b'\0')
        tree.update(file.read_bytes() if file.is_file() and not file.is_symlink() else b'<non-regular>')
    return {'url': data['git_url'], 'ref': data.get('ref') or 'HEAD',
            'revision': revision, 'dirty': bool(dirty), 'trackedContentSha256': tree.hexdigest()}


def installed_graph(project):
    """Read complete PEP 610 provenance, including Foundation's editable caches."""
    paths = list((Path(project) / '.venv').glob('lib/python*/site-packages'))
    paths += [Path(project) / '.venv/Lib/site-packages']
    rows, links = [], []
    roots = {}  # One fresh evidence snapshot per real checkout, per call.
    git_env = _installed_git_environment()
    readers = ThreadPoolExecutor(max_workers=2)
    try:
        try:
            for dist in importlib.metadata.distributions(path=[str(path) for path in paths if path.is_dir()]):
                row = {'name': environments.package_name(dist.metadata['Name']), 'version': dist.version}
                direct = json.loads(dist.read_text('direct_url.json') or '{}')
                if direct:
                    row['directUrl'] = direct
                    parsed = urlsplit(direct.get('url', ''))
                    if parsed.scheme == 'file' and direct.get('dir_info') is not None:
                        path = _file_url_path(parsed).resolve()
                        row['path'] = str(path)
                        for parent in (path, *path.parents):
                            meta = parent / '.amplifier_cache_meta.json'
                            if meta.is_file() and (parent / '.git').exists():
                                if parent not in roots:
                                    roots[parent] = readers.submit(_installed_root, parent, git_env)
                                links.append((row, parent, path))
                                break
                rows.append(row)
        except Exception:
            # Earlier checkout errors retain precedence over later metadata errors.
            for future in roots.values():
                future.result()
            raise
        for row, root, path in links:
            row['cacheSource'] = {**roots[root].result(), 'subdirectory': _cache_subdirectory(path, root)}
    finally:
        # Never leave started reads running after this synchronous call exits.
        readers.shutdown(wait=True, cancel_futures=True)
    names = [row['name'] for row in rows]
    if len(names) != len(set(names)):
        raise ValueError('The worker contains ambiguous duplicate installed distributions.')
    return sorted(rows, key=lambda row: row['name'])


def package_content(project):
    """Compare installed payloads, not just versions and PEP 610 metadata.

    Environment-specific console-script shebangs, installer bookkeeping and
    regenerated bytecode are excluded. Editable source content is separately
    covered by installed_graph's tracked source digest.
    """
    roots = list((Path(project) / '.venv').glob('lib/python*/site-packages'))
    roots += [Path(project) / '.venv/Lib/site-packages']
    digest = hashlib.sha256()
    files = {}
    resolved_parents = {}
    for root in roots:
        if not root.is_dir():
            continue
        resolved_root = os.path.realpath(root)
        for dist in importlib.metadata.distributions(path=[str(root)]):
            for entry in dist.files or ():
                file = os.fspath(dist.locate_file(entry))
                if file.endswith('.pyc') or os.path.basename(file) in {'RECORD', 'direct_url.json', 'INSTALLER', 'REQUESTED'}:
                    continue
                # uv records wheel/cache timestamps beside distribution
                # metadata. Moving identical wheels changes this transport
                # bookkeeping, not installed code. A package's own file of
                # the same name remains part of the payload comparison.
                parts = Path(entry).parts
                if (len(parts) == 2 and parts[0].endswith('.dist-info')
                        and parts[1] == 'uv_cache.json'):
                    continue
                # RECORD can list tens of thousands of files. Resolving every
                # ancestor for every entry turned this check into repeated
                # filesystem walks. Resolve each containing directory once;
                # still resolve file symlinks and reject external payloads.
                directory = os.path.dirname(file)
                parent = resolved_parents.get(directory)
                if parent is None:
                    parent = resolved_parents[directory] = os.path.realpath(directory)
                actual = os.path.realpath(file) if os.path.islink(file) else os.path.join(parent, os.path.basename(file))
                try:
                    contained = os.path.commonpath((actual, resolved_root)) == resolved_root
                except ValueError:  # Different Windows drives cannot share a root.
                    contained = False
                if not contained:
                    continue
                files[os.path.relpath(file, root)] = file
    for name, file in sorted(files.items()):
        digest.update(name.encode() + b'\0')
        with open(file, 'rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
    return digest.hexdigest()


def requirement(row):
    direct = row.get('directUrl') or {}
    vcs = direct.get('vcs_info') or {}
    if vcs.get('vcs') == 'git':
        value = row['name'] + ' @ git+' + direct['url'] + '@' + vcs['commit_id']
        if direct.get('subdirectory'):
            value += '#subdirectory=' + direct['subdirectory']
        return value
    if row.get('path'):
        return row['name'] + ' @ ' + Path(row['path']).as_uri()
    if direct:
        return row['name'] + ' @ ' + direct['url']
    return row['name'] + '==' + row['version']


def override_content(project):
    """Hold the already checked resolver graph while new module deps refresh."""
    data = tomllib.loads((Path(project) / 'uv.lock').read_text())
    lines = []
    for row in data.get('package', []):
        source = row.get('source') or {}
        if source.get('git'):
            parsed = urlsplit(source['git'])
            from urllib.parse import parse_qs
            query = parse_qs(parsed.query)
            value = row['name'] + ' @ git+' + urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', '')) + '@' + parsed.fragment
            if query.get('subdirectory'):
                value += '#subdirectory=' + query['subdirectory'][0]
            lines.append(value)
        elif source.get('registry'):
            lines.append(row['name'] + '==' + row['version'])
        elif source.get('editable') or source.get('directory'):
            path = (Path(project) / (source.get('editable') or source['directory'])).resolve()
            # A direct file requirement loses editable mode during a later
            # uv pip install. Preserve both the path and PEP 610 editability.
            lines.append(('-e ' if source.get('editable') else row['name'] + ' @ ') + path.as_uri())
    return '\n'.join(sorted(lines)) + '\n'


def lock_overrides(project, target):
    Path(target).write_text(override_content(project))
    return Path(target)


def verify_install_overrides(project, target):
    """Verify a recorded policy without re-exporting or rewriting its receipt."""
    target = Path(target)
    if not target.is_file():
        raise ValueError('The recorded worker installation policy is missing; its generation was preserved.')
    policy_file = target.with_name('runtime-install-policy.json')
    if policy_file.exists():
        policy = json.loads(policy_file.read_text())
        valid = (policy.get('version') == 2
                 and policy.get('lockSha256') == hashlib.sha256((Path(project) / 'uv.lock').read_bytes()).hexdigest()
                 and policy.get('overridesSha256') == hashlib.sha256(target.read_bytes()).hexdigest())
    else:
        # 0.20 receipts used the original universal-lock formatter. Do not
        # silently replace those exact policies with a new interpretation.
        valid = target.read_text() == override_content(project)
    if not valid:
        raise ValueError('The recorded worker installation policy changed; its generation was preserved.')
    return target


async def prepare_overrides(project, target, *, owned_root=None):
    """Export resolver-selected markers instead of flattening a universal lock.

    uv owns dependency-edge marker propagation, extras, groups and version
    forks. A frozen/offline export never resolves newer sources. Store its exact
    policy once, so ordinary recorded workers do not depend on exporter changes.
    """
    from .updates import process
    from .deployment import write_private
    project, target = Path(project).resolve(), Path(target)
    if (target.parent / 'runtime-installed.json').exists():
        return verify_install_overrides(project, target)
    uv = shutil.which('uv')
    if not uv:
        raise RuntimeError('Install uv to prepare the Amplifier runtime.')
    output = await process(uv, 'export', '--frozen', '--offline', '--no-emit-project',
                           '--no-header', '--no-hashes', '--no-annotate', '--project', str(project),
                           cwd=project, timeout=90)
    # Exported local requirements are relative to the resolver project, while
    # the module installer can run anywhere. Keep their exact editable paths.
    local_names = {}
    for row in tomllib.loads((project / 'uv.lock').read_text()).get('package', []):
        source = row.get('source') or {}
        path = source.get('editable') or source.get('directory') or source.get('path')
        if path:
            resolved = (project / path).resolve()
            if resolved in local_names and local_names[resolved] != row['name']:
                raise ValueError('An exported local source has ambiguous names in its worker lock.')
            local_names[resolved] = row['name']
    lines = []
    for line in output.splitlines():
        value, separator, marker = line.partition(' ; ')
        editable = value.startswith('-e ')
        reference = value[3:] if editable else value
        if editable or reference.startswith(('.', '/', 'file:')):
            parsed = urlsplit(reference)
            if parsed.scheme == 'file':
                path = _file_url_path(parsed)
            else:
                path = project / reference
            path = path.resolve()
            if path not in local_names:
                raise ValueError('An exported local source did not match its worker lock.')
            # uv exports wheel files as bare URLs. Keep the locked name so
            # a later selected source can supersede only that distribution.
            # Preserve an exported URL's exact spelling, hash and markers.
            url = reference if parsed.scheme == 'file' else path.as_uri()
            value = ('-e ' if editable else local_names[path] + ' @ ') + url
        lines.append(value + separator + marker)
    content = '\n'.join(sorted(lines)) + '\n'
    write_private(target, content, owned_root=owned_root)
    write_private(target.with_name('runtime-install-policy.json'), json.dumps({
        'version': 2, 'lockSha256': hashlib.sha256((project / 'uv.lock').read_bytes()).hexdigest(),
        'overridesSha256': hashlib.sha256(content.encode()).hexdigest(),
    }) + '\n', owned_root=owned_root)
    return target


def frozen_manifest(content, graph):
    """A generation receipt reproduces all installed packages, including locals.

    Future updates start from the packaged branch manifest, never these exact
    generation constraints. Editable paths and their source evidence stay local.
    """
    data = tomllib.loads(content.decode())
    project_name = environments.package_name(data['project']['name'])
    uv = data.setdefault('tool', {}).setdefault('uv', {})
    sources = uv.setdefault('sources', {})
    overrides = list(uv.get('override-dependencies', []))
    qualified = []
    for row in graph:
        if row['name'] == project_name:
            continue
        name = row['name']
        if row.get('path'):
            # Preserve the actual editable module and its checked cache path.
            sources[name] = {'path': row['path'], 'editable': bool(row['directUrl'].get('dir_info', {}).get('editable'))}
            qualified.append(name)
            overrides = [value for value in overrides if environments.package_name(value.split(' ', 1)[0]) != name]
            overrides.append(requirement(row))
        else:
            value = requirement(row)
            qualified.append(value)
            overrides = [value for value in overrides if environments.package_name(value.split(' ', 1)[0]) != name]
            overrides.append(value)
            # A frozen direct reference replaces this receipt's branch source.
            sources.pop(name, None)
    data.setdefault('dependency-groups', {})['qualified-installed'] = qualified
    uv['default-groups'] = sorted(set(uv.get('default-groups', []) + ['qualified-installed']))
    uv['override-dependencies'] = overrides
    return ('# Immutable worker qualification receipt; future updates use the packaged manifest.\n' +
            '\n'.join(json.dumps(key) + ' = ' + environments.toml_value(value) for key, value in data.items()) + '\n').encode()


def _local_directory_identity(row):
    """Compare PEP 610's absent/false editable default without changing evidence.

    https://packaging.python.org/en/latest/specifications/direct-url-data-structure/#local-directories
    Only the literal boolean False is optional; malformed values stay distinct.
    """
    direct = row.get('directUrl')
    if isinstance(direct, dict) and isinstance(direct.get('url'), str):
        info = direct.get('dir_info')
        if (urlsplit(direct['url']).scheme == 'file' and isinstance(info, dict)
                and info.get('editable') is False):
            return {**row, 'directUrl': {**direct, 'dir_info': {
                key: value for key, value in info.items() if key != 'editable'}}}
    return row


async def freeze(manager, generation, project, *, baseline_manifest=None):
    """Reproduce the prepared graph; keep inherited baseline policy separate.

    Fresh component updates use packaged baseline policy. Lazy profiles pass
    their parent's policy rather than claiming adoption of newer declarations.
    """
    from .updates import process
    receipt = environments.receipt_directory(manager.home, generation)
    if (receipt / 'runtime.lock').exists():
        raise ValueError('A recorded worker generation cannot be refreshed.')
    from .runtime_retained_dependencies import verify as verify_retained_dependencies
    await asyncio.to_thread(verify_retained_dependencies, project)
    # Filesystem scans and payload hashing must not stall the serving event
    # loop while existing conversations continue on their pinned generation.
    graph = await asyncio.to_thread(installed_graph, project)
    from .runtime_registry_updates import verify_candidate, RECEIPT as registry_receipt
    registry_path = receipt / registry_receipt
    if registry_path.exists():
        await asyncio.to_thread(verify_candidate, project, json.loads(registry_path.read_text()), graph=graph)
    from .runtime_source_policy import freeze_policies
    policies = freeze_policies(manager.home, generation, project, graph)
    checked_path = receipt / 'runtime-sources.json'
    checked = json.loads(checked_path.read_text()) if checked_path.exists() else {}
    installed = environments.installed_sources(project, graph=graph, tracked=checked)
    for name, policy in checked.items():
        source = installed.get(name, {})
        mismatches = []
        if not source or source.get('override'):
            mismatches.append('source')
        for field, actual, expected in (
                ('repository', source.get('url'), policy['url']),
                ('revision', source.get('current'), policy['revision']),
                ('subdirectory', source.get('subdirectory', ''), policy.get('subdirectory', ''))):
            if field == 'repository':
                from .updates import source_key
                try:
                    if source_key(actual, 'HEAD') == source_key(expected, 'HEAD'):
                        continue  # Identity only; retain both original receipt spellings.
                except (ValueError, TypeError, AttributeError):
                    pass  # Invalid/missing origins remain mismatches below.
            if actual != expected:
                mismatches.append(field)
        if mismatches:
            error = ValueError('The installed worker differs from its checked source policy.')
            error.diagnostic_facts = {
                'reason': 'runtime-installed-source-mismatch', 'package': name,
                'resolutionMismatches': mismatches,
            }
            import re
            for key, value in (('expectedRevision', policy.get('revision')),
                               ('observedRevision', source.get('current'))):
                if isinstance(value, str) and re.fullmatch(r'[a-f0-9]{40}', value):
                    error.diagnostic_facts[key] = value
            raise error
        policies[name] = policy
    from .runtime_source_policy import qualify_cache_policies
    policies = await qualify_cache_policies(policies, checked, process)
    baseline_manifest = environments.declared_manifest() if baseline_manifest is None else baseline_manifest
    from .runtime_source_policy import qualify_app_policies
    policies = await qualify_app_policies(policies, checked, project, baseline_manifest, process)
    if not graph:
        raise ValueError('The prepared worker has no installed distribution evidence.')
    # Qualification reproduces the prepared policy, not newer app declarations.
    # A lazy profile can start from an older generation after an app update.
    content = frozen_manifest((Path(project) / 'pyproject.toml').read_bytes(), graph)
    # Share only a fully qualified immutable graph with the same Python/OS
    # contract. Active environments are never uv-synced or repaired in place.
    # Generation receipts retain separate ref policy and rollback identity.
    import platform
    import sys
    import uuid
    from filelock import AsyncFileLock
    def identity(rows):
        result = []
        for row in rows:
            row = _local_directory_identity(row)
            direct = json.loads(json.dumps(row.get('directUrl') or {}))
            if direct.get('vcs_info'):
                direct['vcs_info'].pop('requested_revision', None)
            result.append({**row, 'directUrl': direct})
        return result
    python_config = Path(project) / '.venv/pyvenv.cfg'
    python_version = next((line.partition('=')[2].strip() for line in python_config.read_text().splitlines()
                           if line.partition('=')[0].strip() == 'version'), None) if python_config.exists() else None
    payload = await asyncio.to_thread(package_content, project)
    contract = {'manifest': content.decode(), 'graph': identity(graph), 'payload': payload,
                'python': python_version or list(sys.version_info[:2]), 'platform': platform.system(), 'machine': platform.machine()}
    key = hashlib.sha256(json.dumps(contract, sort_keys=True).encode()).hexdigest()[:32]
    final = Path(manager.home) / 'runtime' / ('q-' + key)
    final.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncFileLock(final.with_name('.' + final.name + '.lock')):
        reusable = False
        marker = final / 'qualification.json'
        if marker.exists() and not final.is_symlink():
            try:
                saved = json.loads(marker.read_text())
                actual = await asyncio.to_thread(installed_graph, final)
                reusable = (saved.get('key') == key and (final / 'pyproject.toml').read_bytes() == content
                            and identity(actual) == identity(graph)
                            and await asyncio.to_thread(package_content, final) == payload
                            and saved.get('lockSha256') == hashlib.sha256((final / 'uv.lock').read_bytes()).hexdigest())
            except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
                reusable = False  # Preserve uncertain environments and qualify a fresh one.
        if not reusable:
            if final.exists():
                # Preserve uncertain/changed environments; a fresh project is
                # cheaper than risking modification beneath another reader.
                final = final.with_name(final.name + '-' + uuid.uuid4().hex[:8])
            final.mkdir(parents=True)
            (final / 'pyproject.toml').write_bytes(content)
            uv = shutil.which('uv')
            shutil.copy2(Path(project) / 'uv.lock', final / 'uv.lock')
            await manager.diagnostics.run('ecosystem-runtime-freeze', process, uv, 'lock', '--project', str(final), '--python', '3.13', timeout=900)
            await manager.diagnostics.run('ecosystem-runtime-freeze-install', process, uv, 'sync', '--locked', '--project', str(final), '--python', '3.13', timeout=900)
            actual = await asyncio.to_thread(installed_graph, final)
            if identity(actual) != identity(graph) or await asyncio.to_thread(package_content, final) != payload:
                raise ValueError('The frozen worker installation differs from its prepared source graph.')
            from .deployment import write_private
            write_private(final / 'qualification.json', json.dumps({'key': key,
                'lockSha256': hashlib.sha256((final / 'uv.lock').read_bytes()).hexdigest()}), owned_root=manager.home)
        else:
            manager.diagnostics.record('ecosystem-runtime-reuse', 'succeeded')
    from .deployment import write_private
    write_private(receipt / 'runtime-project.json', json.dumps({'project': final.name}), owned_root=manager.home)
    receipt.joinpath('runtime-base.toml').write_bytes(baseline_manifest)
    shutil.copy2(final / 'pyproject.toml', receipt / 'runtime.toml')
    shutil.copy2(final / 'uv.lock', receipt / 'runtime.lock')
    receipt.joinpath('runtime-sources.json').write_text(json.dumps(policies, indent=2) + '\n')
    await manager.diagnostics.run('ecosystem-runtime-policy', prepare_overrides, final, receipt / 'runtime-install-overrides.txt', owned_root=manager.home)
    receipt.joinpath('runtime-installed.json').write_text(json.dumps(actual, indent=2) + '\n')
    # Qualification owns this disposable preparation environment. Keep only
    # the frozen graph after every installer has exited; never accumulate a
    # second venv per successful update. Unusual editable references preserve it.
    original = Path(project)
    if (original != final and not original.is_symlink()
            and original.parent.resolve() == (Path(manager.home) / 'runtime').resolve()
            and original != environments.project_path(manager.home)
            and not original.name.startswith('q-')
            and str(original.resolve()) not in json.dumps(actual)):
        await asyncio.to_thread(shutil.rmtree, original)
    return final


def verify_recorded(project, receipt, *, allow_additions=False, expected=None):
    """Compare the installed packages with a recorded list.

    A caller that has read and validated the record passes it as `expected`.
    The comparison then uses exactly that list: a record that disappears after
    the caller's read cannot turn the comparison into a silent pass.
    """
    if expected is None:
        evidence = Path(receipt) / 'runtime-installed.json'
        if not evidence.exists():
            return
        expected = json.loads(evidence.read_text())
    actual = installed_graph(project)
    if allow_additions:
        names = {row['name'] for row in expected}
        actual = [row for row in actual if row['name'] in names]
    if ([_local_directory_identity(row) for row in actual]
            != [_local_directory_identity(row) for row in expected]):
        raise ValueError('The worker graph changed after qualification; its recorded generation was preserved.')


def active_install_overrides(home, current_override=None, *, on_verified=None):
    """Use a recorded generation's ordinary installer policy, never refresh.

    An explicit user override remains authoritative. Legacy generations have no
    new policy. Validate an existing graph before mounting another conversation.
    """
    from .updates import selected_release
    generation = selected_release(home)
    receipt = environments.receipt_directory(home, generation)
    if not (receipt / 'runtime-installed.json').exists():
        return None
    target = receipt / 'runtime-install-overrides.txt'
    compatibility = Path(__file__).parent / 'runtime_deps/compatibility.txt'
    if current_override and current_override not in {str(target), str(compatibility)}:
        return None
    project = environments.project_path(home, generation)
    if (project / 'uv.lock').read_bytes() != (receipt / 'runtime.lock').read_bytes():
        raise ValueError('The recorded worker installation policy changed; its generation was preserved.')
    verify_install_overrides(project, target)
    expected = json.loads((receipt / 'runtime-installed.json').read_text())
    verify_recorded(project, receipt, allow_additions=True, expected=expected)
    if on_verified is not None:
        on_verified(project, receipt, expected)
    return target
