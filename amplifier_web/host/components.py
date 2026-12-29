"""One source per host-selected component, including late child declarations.

Only declared host behaviors and required host dependencies own sources. Bundle
configuration keeps normal later-overlay precedence and distinct mount instances.
This policy selects sources; Foundation activates them and Core validates imports.
"""
from __future__ import annotations

import copy
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit


class HostComponentConflict(ValueError):
    def __init__(self):
        super().__init__('Host-selected components have incompatible identities or source ownership. '
                         'Check the app behavior module declarations and instance IDs; no session was started.')


def merge_modules(*groups):
    """Merge actual duplicates without losing instance_id-only declarations."""
    result, indexes = [], {}
    for rows in groups:
        if not isinstance(rows, list):
            raise HostComponentConflict()
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('module'), str):
                raise HostComponentConflict()
            identity = row.get('id') or row.get('instance_id') or row['module']
            if not isinstance(identity, str) or (row.get('id') and row.get('instance_id')
                                               and row['id'] != row['instance_id']):
                raise HostComponentConflict()
            if identity in indexes:
                from amplifier_foundation import deep_merge
                index = indexes[identity]
                if result[index]['module'] != row['module']:
                    raise HostComponentConflict()
                result[index] = deep_merge(result[index], row)
            else:
                indexes[identity] = len(result)
                result.append(copy.deepcopy(row))
    return result


def agent_roster(value):
    """Access selectors are not declaration mappings; never rewrite the selector."""
    if isinstance(value, dict):
        return value
    if value in ("all", "none") or (
            isinstance(value, list) and all(isinstance(name, str) for name in value)):
        return {}
    raise ValueError('Agent declarations must be a mapping, "all", "none", or a list of names.')


def declarations(plan):
    for section in ('providers', 'tools', 'hooks'):
        yield from plan.get(section, [])
    for row in plan.get('session', {}).values():
        if isinstance(row, dict) and 'module' in row:
            yield row
    yield from plan.get('spawn', {}).get('tools', [])
    for agent in agent_roster(plan.get('agents', {})).values():
        if isinstance(agent, dict):
            yield from declarations(agent)


async def prepare_bundle(bundle, *, source_home=None, **kwargs):
    """Activate nested declarations without treating access selectors as rosters.

    Foundation's ordinary preparation visits immediate agents only; its batched
    walk assumes every nested agents value is a mapping. Flatten an activation-
    only copy, then retain the exact executable plan and original bundle.
    """
    from amplifier_foundation.sources.policy import SourceResolutionDenied, admitted_source, source_resolution_restricted
    physical = {}
    if source_home is not None:
        # Canonicalize before Foundation records source-qualified provider
        # paths and before Core/modes capture the plan. Never relabel those
        # hints after preparation or reverify repositories at checkpoints.
        original = bundle.to_mount_plan()
        plan = portable_module_sources(original, source_home)
        # Keep the exact physical activation and source-policy observation.
        # Foundation already retains original/effective provider hints; this
        # translation exists only during this preparation, not at checkpoints.
        # Under a restricted packaged runtime, do not pin a converted retired
        # packaged-release source back to the old path outside the active bundle.
        restricted_bundle = None
        if source_resolution_restricted():
            bundle_env = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
            if bundle_env:
                restricted_bundle = Path(bundle_env).expanduser().resolve()
        resolved_home = Path(source_home).resolve()
        for before, after in zip(declarations(original), declarations(plan)):
            if before.get('source') == after.get('source'):
                continue
            if restricted_bundle is not None:
                local = _normalized_local_path(before.get('source'))
                if (local is not None
                        and _packaged_source_descriptor(local, resolved_home, None, None) is not None
                        and not local.resolve().is_relative_to(restricted_bundle)):
                    continue
            physical[(after['module'], after.get('source'))] = before['source']
        for key in ('providers', 'tools', 'hooks', 'session', 'spawn', 'agents'):
            if key in plan:
                setattr(bundle, key, plan[key])
    if physical or source_resolution_restricted():
        resolve = kwargs.get('source_resolver')
        def source_resolver(module, source):
            selected = physical.get((module, source), source)
            selected = resolve(module, selected) if resolve is not None else selected
            # Use Foundation's source-resolution failure boundary: provider
            # failures retain account identity; other module failures abort.
            # Activation still verifies package integrity before importing.
            try:
                admitted_source(selected, base_path=getattr(bundle, 'base_path', None) or Path.cwd(), purpose='package')
            except SourceResolutionDenied as error:
                if isinstance(module, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', module):
                    raise SourceResolutionDenied(
                        f"Module '{module}' cannot be activated (purpose=package): {error}"
                    ) from None
                raise
            return selected
        kwargs['source_resolver'] = source_resolver
    projected = copy.copy(bundle)
    projected.agents = {}
    agent_names = {}

    def visit(values, path=()):
        for name, definition in agent_roster(values).items():
            if not isinstance(definition, dict):
                continue
            key = json.dumps((*path, name))
            agent_names[key] = name
            projected.agents[key] = {k: copy.deepcopy(v) for k, v in definition.items() if k != 'agents'}
            visit(definition.get('agents', {}), (*path, name))

    # Leave ordinary/mock bundles on their existing direct preparation path.
    if not any(isinstance(agent, dict) and 'agents' in agent for agent in getattr(bundle, 'agents', {}).values()):
        return await bundle.prepare(**kwargs)
    visit(bundle.agents)
    # Preparation-only keys must not leak into host provider failure policy or
    # retained diagnostics. Foundation reports the declared agent's own name.
    from dataclasses import replace
    def attribution(failure):
        return replace(failure, agent_name=agent_names.get(failure.agent_name, failure.agent_name))
    policy = kwargs.get('provider_failure_policy')
    if policy is not None:
        async def failed(failure):
            await policy(attribution(failure))
        kwargs['provider_failure_policy'] = failed
    prepared = await projected.prepare(**kwargs)
    if hasattr(prepared, 'provider_preparation_failures'):
        prepared.provider_preparation_failures = tuple(attribution(failure)
            for failure in prepared.provider_preparation_failures)
    prepared.bundle = bundle
    prepared.mount_plan = bundle.to_mount_plan()
    return prepared


def git_source(source):
    """Keep full repository identity; never infer ownership from a basename."""
    if not isinstance(source, str) or not source.startswith('git+'):
        return None
    base, _, fragment = source.partition('#')
    # Revision separators occur after the URL authority (which may contain @).
    parsed = urlsplit(base[4:])
    path, at, revision = parsed.path.rpartition('@')
    repository = base[:-(len(revision) + 1)] if at else base
    return repository.removesuffix('.git'), base, fragment


def _normalized_local_path(source, *, reject_traversal=False):
    if not isinstance(source, str):
        return None
    if source.startswith('file:'):
        from amplifier_foundation.paths.resolution import parse_uri, strip_uri_drive_prefix
        parsed = parse_uri(source)
        path_text = parsed.path
        if source.startswith('file://'):
            address = urlsplit(source)
            if address.netloc not in {'', 'localhost'}:
                return None
            path_text = unquote(address.path)
        else:
            path_text = unquote(path_text)
        path = Path(strip_uri_drive_prefix(path_text))
        if parsed.subpath:
            subpath = unquote(parsed.subpath)
            if reject_traversal and '..' in Path(subpath).parts:
                return None
            path /= subpath
    else:
        raw_source = source
        if os.name == 'nt':
            from ..consumer_runtime import _strip_windows_io_prefix
            raw_source = _strip_windows_io_prefix(raw_source)
        path = Path(raw_source)
    if not path.is_absolute():
        return None
    if reject_traversal and '..' in path.parts:
        return None
    return Path(os.path.normpath(path))


def _packaged_source_root_rel(parts):
    if (len(parts) >= 3 and parts[0] == 'runtime' and parts[1] == 'sources'
            and re.fullmatch(r'[a-f0-9]{24}', parts[2])):
        return f'runtime/sources/{parts[2]}'
    if len(parts) >= 2 and parts[0] == 'runtime' and re.fullmatch(r'[a-f0-9]{8}', parts[1]):
        return f'runtime/{parts[1]}'
    return None


def _packaged_source_descriptor(path, home, consumer_payload, consumer_sha):
    if consumer_payload is not None and path.is_relative_to(consumer_payload):
        root_rel = _packaged_source_root_rel(path.relative_to(consumer_payload).parts)
        if root_rel is not None:
            return consumer_payload, consumer_payload, root_rel, consumer_sha, None
    parts = path.relative_to(home).parts if path.is_relative_to(home) else ()
    if (len(parts) >= 7 and parts[:2] == ('updates', 'applications')
            and re.fullmatch(r'[a-f0-9]{40}', parts[2])
            and re.fullmatch(r'[a-f0-9]{32}', parts[3])
            and parts[4] == 'payload'):
        root_rel = _packaged_source_root_rel(parts[5:])
        if root_rel is not None:
            return home.joinpath(*parts[:5]), home, root_rel, None, (parts[2], parts[3])
    if (len(parts) >= 6 and parts[:2] == ('updates', 'a')
            and re.fullmatch(r'[a-f0-9]{32}', parts[2])
            and parts[3] == 'payload'):
        root_rel = _packaged_source_root_rel(parts[4:])
        if root_rel is not None:
            return home.joinpath(*parts[:4]), home, root_rel, None, (None, parts[2])
    return None


def _load_packaged_payload(payload, owner, expected_sha, generation_identity, home):
    from ..consumer_bundles import _regular
    from ..consumer_runtime import _load_runtime_for_worker
    from ..staged_sources import owned_path

    owned_path(payload, owner)
    validated_meta = None
    if expected_sha is None:
        expected_rev, expected_gen = generation_identity
        validated_path = owned_path(payload.parent / 'validated.json', home)
        if _regular(validated_path).st_size > 4 * 1024 * 1024:
            return None
        validated = json.loads(validated_path.read_bytes())
        selection = validated.get('consumerBundle') if isinstance(validated, dict) else None
        expected_sha = selection.get('manifestSha256') if isinstance(selection, dict) else None
        revision = validated.get('revision') if isinstance(validated, dict) else None
        version = validated.get('version') if isinstance(validated, dict) else None
        target = selection.get('target') if isinstance(selection, dict) else None
        if (not isinstance(validated, dict) or validated.get('generation') != expected_gen
                or not isinstance(revision, str) or not re.fullmatch(r'[a-f0-9]{40}', revision)
                or (expected_rev is not None and revision != expected_rev)
                or not isinstance(version, str) or not version
                or not isinstance(target, str) or not target
                or not isinstance(expected_sha, str)
                or not re.fullmatch(r'[a-f0-9]{64}', expected_sha)):
            return None
        validated_meta = (revision, version, target)
    runtime = _load_runtime_for_worker(payload, expected_sha256=expected_sha)
    if validated_meta is not None:
        revision, version, target = validated_meta
        if (runtime.manifest.get('source') != revision
                or runtime.manifest.get('version') != version
                or runtime.manifest.get('target') != target):
            return None
    roots_by_rel = {row['root']: row['uri'] for row in runtime.sources}
    files_by_path = {row['path']: row for row in runtime.manifest['files']}
    return runtime, roots_by_rel, files_by_path


def _packaged_portable_source(path, descriptor, payloads, verified_paths, home):
    from ..consumer_bundles import _io_path, _verify_member
    from ..staged_sources import owned_path

    if path in verified_paths:
        return verified_paths[path]
    verified_paths[path] = None
    payload, owner, root_rel, expected_sha, generation_identity = descriptor
    if payload not in payloads:
        payloads[payload] = None
        payloads[payload] = _load_packaged_payload(payload, owner, expected_sha, generation_identity, home)
    loaded = payloads[payload]
    if loaded is None:
        return None
    runtime, roots_by_rel, files_by_path = loaded
    io_path = _io_path(path)
    io_payload = _io_path(payload)
    owned_path(io_path, io_payload)
    if any(part.is_junction() for part in (io_path, *io_path.parents)
           if part == io_payload or part.is_relative_to(io_payload)):
        raise ValueError('A staged source uses a directory junction.')
    if not io_path.exists():
        return None
    uri = roots_by_rel.get(root_rel)
    if uri is None:
        return None
    rel_to_payload = path.relative_to(payload).as_posix()
    if io_path.is_dir():
        prefix = rel_to_payload + '/'
        if not any(member.startswith(prefix) for member in files_by_path):
            return None
        runtime._verify_tree(path)
    elif io_path.is_file():
        entry = files_by_path.get(rel_to_payload)
        if entry is None:
            return None
        _verify_member(path, entry)
    else:
        return None
    suffix = path.relative_to(payload / root_rel).as_posix()
    portable = uri + ('#subdirectory=' + suffix if suffix != '.' else '')
    verified_paths[path] = portable
    return portable


_PORTABLE_REMOTE_PREFIXES = (
    'git+https://', 'git+http://', 'git+ssh://',
    'https://', 'http://', 'zip+https://', 'zip+http://',
)


def _is_garbage_collected_packaged_source(path, home):
    """True only when path is under an owned home packaged-release layout whose payload is absent."""
    import stat

    descriptor = _packaged_source_descriptor(path, home, None, None)
    if descriptor is None:
        return False
    payload = descriptor[0]
    reparse_flag = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
    try:
        rel_parts = payload.relative_to(home).parts
    except ValueError:
        return False
    current = home
    for index, part in enumerate(rel_parts):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return True
        except OSError:
            return False
        if (stat.S_ISLNK(info.st_mode)
                or (reparse_flag and (getattr(info, 'st_file_attributes', 0) & reparse_flag))
                or not stat.S_ISDIR(info.st_mode)):
            return False
        if index == len(rel_parts) - 1:
            return False
    return False


def can_fallback_garbage_collected_packaged_plan(plan, home):
    """True only when an already-normalized plan fails solely on absent GC'd packaged releases."""
    if home is None or not isinstance(plan, dict):
        return False
    home = Path(home).resolve()
    saw_gc_packaged = False
    for row in declarations(plan):
        source = row.get('source')
        if not isinstance(source, str):
            continue
        if source.startswith(_PORTABLE_REMOTE_PREFIXES):
            continue
        try:
            strict_path = _normalized_local_path(source, reject_traversal=True)
        except (ValueError, TypeError):
            return False
        if strict_path is not None and _is_garbage_collected_packaged_source(strict_path, home):
            saw_gc_packaged = True
            continue
        return False
    return saw_gc_packaged


def portable_module_sources(plan, home):
    """Replace verified managed checkout and packaged locations, not user choices.

    A saved mount plan outlives reset's generation directories and packaged app
    updates. Retain its exact repository/ref/subdirectory instead of that
    disposable location. Unknown, changed or external local sources stay
    verbatim; this is not a repair or a fallback to the current bundle. Inspect
    only roots used by this plan, once per call, never the cache inventory or
    other conversations.
    """
    result = copy.deepcopy(plan)
    if home is None or not isinstance(result, dict):
        return result
    home = Path(home).resolve()
    # Qualification has its own app home but uses the explicitly selected
    # shared store. Do not infer ownership from an arbitrary ancestor.
    shared = os.environ.get('AMPLIFIER_SOURCE_STORE')
    shared_objects = Path(shared).expanduser().resolve() / 'objects' if shared else None
    consumer_bundle = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
    consumer_sha = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE_SHA256')
    consumer_payload = (Path(consumer_bundle).expanduser().resolve()
                        if consumer_bundle and consumer_sha and re.fullmatch(r'[a-f0-9]{64}', consumer_sha)
                        else None)
    inspected, converted, payloads, verified_paths = {}, {}, {}, {}

    def git(root, *args):
        return subprocess.check_output(
            ['git', '--no-optional-locks', '--literal-pathspecs', '-C', str(root), *args],
            stderr=subprocess.DEVNULL, text=True, timeout=10,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)).strip()

    for row in declarations(result):
        source = row.get('source')
        if not isinstance(source, str):
            continue
        if source in converted:
            row['source'] = converted[source]
            continue
        converted[source] = source
        try:
            strict_path = _normalized_local_path(source, reject_traversal=True)
            if strict_path is not None:
                packaged = _packaged_source_descriptor(strict_path, home, consumer_payload, consumer_sha)
                if packaged is not None:
                    portable = _packaged_portable_source(strict_path, packaged, payloads, verified_paths, home)
                    if portable is not None:
                        row['source'] = converted[source] = portable
                    continue
            path = strict_path if strict_path is not None else _normalized_local_path(source)
            if path is None:
                continue
            parts = path.relative_to(home).parts if path.is_relative_to(home) else ()
            if shared_objects is not None and path.is_relative_to(shared_objects):
                base = shared_objects
            elif parts[:2] in {('foundation', 'cache'), ('source-store', 'objects')}:
                base = home.joinpath(*parts[:2])
            elif parts[:2] == ('updates', 'releases') and parts[3:5] == ('foundation', 'cache'):
                base = home.joinpath(*parts[:5])
            else:
                continue
            from ..staged_sources import owned_path
            owned_path(path, base)
            if not path.exists():
                continue
            root = path
            while root != base and not (root / '.git').exists():
                root = root.parent
            if root == base:
                continue
            if root not in inspected:
                from amplifier_foundation.sources.shared import clean_checkout
                from ..updates import source_key
                inspected[root] = None
                metadata = owned_path(root / '.amplifier_cache_meta.json', base)
                data = json.loads(metadata.read_text())
                revision, url = data['commit'], data['git_url']
                if base == shared_objects:
                    from amplifier_foundation.sources.shared import SharedSourceStore
                    if SharedSourceStore(shared_objects.parent).checkout(url, revision) != root:
                        continue
                remote = urlsplit(url)
                if (remote.query or remote.fragment or remote.password
                        or remote.scheme in {'http', 'https'} and remote.username
                        or not re.fullmatch('[a-f0-9]{40}', revision)
                        or Path(git(root, 'rev-parse', '--show-toplevel')).resolve() != root
                        or git(root, 'rev-parse', 'HEAD') != revision
                        or source_key(git(root, 'config', '--local', '--no-includes',
                                          '--get', 'remote.origin.url'), 'HEAD')[0]
                        != source_key(url, 'HEAD')[0]
                        or not clean_checkout(root)):
                    continue
                inspected[root] = 'git+' + url + '@' + revision
            reference = inspected[root]
            if reference is None:
                continue
            suffix = path.relative_to(root).as_posix()
            # Existing but untracked/ignored module directories cannot be
            # reconstructed from the commit, even in an otherwise clean cache.
            if suffix != '.' and not git(root, 'ls-tree', 'HEAD', '--', suffix):
                continue
            row['source'] = converted[source] = reference + ('#subdirectory=' + suffix if suffix != '.' else '')
        except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            # Provenance is optional evidence, never authority to discard local
            # changes or manufacture a replacement for a retired legacy path.
            continue
    return result


def installed_package_source(distribution_name, package_name):
    """Locate a host dependency without importing code from a cache checkout."""
    distribution = importlib.metadata.distribution(distribution_name)
    direct = json.loads(distribution.read_text('direct_url.json') or '{}')
    if direct.get('dir_info', {}).get('editable') is True:
        parsed = urlsplit(direct.get('url', ''))
        if parsed.scheme != 'file' or parsed.netloc not in ('', 'localhost'):
            raise ValueError('The installed host component has unsupported local source metadata.')
        root = Path(unquote(parsed.path)).resolve()
        candidates = [root / package_name, root / 'src' / package_name]
    else:
        candidates = [Path(distribution.locate_file(package_name)).resolve()]
    candidates = [path for path in candidates if (path / '__init__.py').is_file()]
    spec = importlib.util.find_spec(package_name)
    if (len(candidates) != 1 or spec is None or not spec.origin
            or Path(spec.origin).resolve() != (candidates[0] / '__init__.py').resolve()):
        raise ValueError('The host component import does not match its installed distribution; its source was preserved.')
    return str(candidates[0])


class HostComponents:
    def __init__(self, sources=None, installed=None, *, resolved_plan=False):
        self.sources = dict(sources or {})
        self.installed = dict(installed or {})
        self.resolved_plan = resolved_plan
        self.repositories = {}
        self.roots = {}
        self.path_roots = {}

    def select(self, module, source):
        if module in self.installed:
            return
        if not isinstance(source, str) or not source:
            return
        self.sources[module] = source
        git = git_source(source)
        if git:
            self.repositories[git[0]] = git[1]
            for identity, value in self.sources.items():
                sibling = git_source(value)
                if sibling and sibling[0] == git[0]:
                    self.sources[identity] = git[1] + ('#' + sibling[2] if sibling[2] else '')

    def select_bundle(self, bundle, overrides):
        for row in declarations(bundle.to_mount_plan()):
            source = overrides.get(row['module']) or row.get('source')
            if isinstance(source, str) and source.startswith('./') and bundle.base_path:
                source = str((bundle.base_path / source).resolve())
            self.select(row['module'], source)
        self.roots.update(bundle.source_base_paths)
        if bundle.name and bundle.base_path:
            self.roots.setdefault(bundle.name, bundle.base_path)

    def select_defaults(self, bundle, base, overrides):
        """Preserve only base pins that collide with this default's declarations."""
        declared = getattr(bundle, '_host_default_sources', None)
        if declared is None:
            declared = [(row['module'], row.get('source'))
                        for row in declarations(bundle.to_mount_plan())]
        modules = {module for module, _ in declared}
        repositories = set()
        for module, source in declared:
            git = git_source(overrides.get(module) or source)
            if git:
                repositories.add(git[0])
        self.select_bundle(bundle, overrides)
        for row in declarations(base.to_mount_plan()):
            source = overrides.get(row['module']) or row.get('source')
            git = git_source(source)
            if row['module'] not in modules and (not git or git[0] not in repositories):
                continue
            # Non-Git sources collide by module only, never by a shared None
            # repository. Resolve relative base pins against their own bundle.
            if isinstance(source, str) and source.startswith('./') and base.base_path:
                source = str((base.base_path / source).resolve())
            self.select(row['module'], source)

    def source(self, module, source, *, installed=False):
        if installed and module in self.installed:
            return self.installed[module]()
        if module in self.sources:
            return self.sources[module]
        git = git_source(source)
        target = self.repositories.get(git[0]) if git else None
        if target:
            return target + ('#' + git[2] if git[2] else '')
        if isinstance(source, str):
            parsed = urlsplit(source)
            path = Path(unquote(parsed.path)) if parsed.scheme == 'file' else Path(source)
            if parsed.scheme in ('', 'file') and path.is_absolute():
                for old, chosen in self.path_roots.items():
                    if path.is_relative_to(old):
                        replacement = chosen / path.relative_to(old)
                        return (replacement.as_uri() + ('#' + parsed.fragment if parsed.fragment else '')
                                if parsed.scheme == 'file' else str(replacement))
        return source

    def owns(self, module, source):
        git = git_source(source)
        if module in self.sources or module in self.installed or (git and git[0] in self.repositories):
            return True
        if isinstance(source, str):
            parsed = urlsplit(source)
            path = Path(unquote(parsed.path)) if parsed.scheme == 'file' else Path(source)
            if parsed.scheme in ('', 'file') and path.is_absolute():
                return any(path.is_relative_to(root) for root in [*self.path_roots, *self.roots.values()])
        return False

    def normalize(self, plan):
        result = copy.deepcopy(plan)
        def visit(node):
            for section in ('providers', 'tools', 'hooks'):
                if section in node:
                    node[section] = merge_modules(node[section])
            if isinstance(node.get('spawn', {}).get('tools'), list):
                node['spawn']['tools'] = merge_modules(node['spawn']['tools'])
            for agent in agent_roster(node.get('agents', {})).values():
                if isinstance(agent, dict):
                    visit(agent)
        visit(result)
        for row in declarations(result):
            selected = self.source(row['module'], row.get('source'))
            if selected is not None:
                row['source'] = selected
        return result

    def apply(self, bundle):
        old_roots = dict(getattr(bundle, 'source_base_paths', {}))
        for namespace, root in self.roots.items():
            old = old_roots.get(namespace)
            if old and Path(old) != Path(root):
                self.path_roots[Path(old)] = Path(root)
        plan = self.normalize(bundle.to_mount_plan())
        for key in ('providers', 'tools', 'hooks', 'session', 'spawn', 'agents'):
            if key in plan:
                setattr(bundle, key, plan[key])
        # Foundation composes namespaces first-wins. Host-selected behaviors
        # must also own their package/resource roots, not only module source rows.
        for namespace, root in self.roots.items():
            old = old_roots.get(namespace)
            if old and Path(old) != Path(root):
                for key, path in bundle.context.items():
                    if key.startswith(namespace + ':') and Path(path).is_relative_to(old):
                        bundle.context[key] = Path(root) / Path(path).relative_to(old)
        if self.roots:
            bundle.source_base_paths.update(self.roots)
        bundle._host_components = self
        return bundle


def compose_bundles(base, overlay):
    """Retain Foundation resources/provenance and host instance merge semantics."""
    result = base.compose(overlay)
    for section in ('providers', 'tools', 'hooks'):
        setattr(result, section, merge_modules(getattr(base, section), getattr(overlay, section)))
    return result


def discovery_sources(*groups):
    """Stable additive discovery, including typed MCP sources selected by users."""
    result = []
    seen = set()
    for group in groups:
        for source in group:
            key = json.dumps(source, sort_keys=True, ensure_ascii=False, allow_nan=False)
            if key not in seen:
                seen.add(key)
                result.append(copy.deepcopy(source))
    return result


def imagegen_defaults(base, behavior):
    """Add image discovery without replacing an explicit root tool's policy.

    The canonical host behavior adds a capability; module settings still choose
    its configuration. Persisting the default in an explicit app list must not
    change that policy. These tools expose fixed names, so a named module instance
    also counts as an existing mount. Other overlays keep normal precedence.
    """
    base, behavior = copy.deepcopy(base), copy.deepcopy(behavior)
    existing = {row['module'] for row in base.tools}
    skill_paths = []
    for row in behavior.tools:
        if row['module'] == 'tool-skills':
            skill_paths.extend(row.get('config', {}).get('skills', []))
    if 'tool-skills' in existing:
        for row in base.tools:
            if row['module'] == 'tool-skills':
                config = row.setdefault('config', {})
                config['skills'] = discovery_sources(config.get('skills', []), skill_paths)
    behavior.tools = [row for row in behavior.tools
                      if row['module'] not in {'tool-image', 'tool-skills'} or row['module'] not in existing]
    return base, behavior


def capability_defaults(base, behavior, defaults):
    """Add discovery and missing modules without overriding prior choices.

    A default behavior is not a user configuration overlay. Fixed-name tools
    and hooks already declared by a root/earlier behavior keep their identity,
    source and configuration. Only additive discovery paths are extended.
    Scoped module settings are applied afterward by the host.
    """
    base, behavior = copy.deepcopy(base), copy.deepcopy(behavior)

    def prepare(node):
        for row in declarations(node):
            if row['module'] in defaults:
                row.setdefault('config', {}).update(copy.deepcopy(defaults[row['module']]))

    plan = behavior.to_mount_plan()
    # Selection follows duplicate removal. Retain the original collision set,
    # including a default whose only declaration was an existing root module.
    behavior._host_default_sources = [(row['module'], row.get('source'))
                                      for row in declarations(plan)]
    prepare(plan)
    for section in ('tools', 'hooks', 'agents', 'spawn'):
        if section in plan:
            setattr(behavior, section, plan[section])
    for section in ('tools', 'hooks'):
        existing = getattr(base, section)
        additions = []
        for row in getattr(behavior, section):
            previous = [item for item in existing if item['module'] == row['module']]
            if not previous:
                additions.append(row)
                continue
            # Preserve explicit empty/restrictive configurations too. These two
            # paths add capability discovery; settings can still replace them.
            path_key = {'tool-skills': 'skills', 'hooks-mode': 'search_paths'}.get(row['module'])
            if path_key:
                for item in previous:
                    config = item.setdefault('config', {})
                    config[path_key] = discovery_sources(
                        config.get(path_key, []), row.get('config', {}).get(path_key, []))
        setattr(behavior, section, additions)
    # A default can introduce a specialist, not reconfigure a same-named one.
    behavior.agents = {name: agent for name, agent in behavior.agents.items()
                       if name not in base.agents}
    return base, behavior


def explicit_context_forwarding(bundle, settings, default_instances=()):
    """Legacy forwarding needs configuration, not just ambient credentials.

    The canonical logging behavior carries the ambient placeholders itself.
    Existing literal/custom bindings and scoped scalar/destination overrides
    are explicit selections. Empty destinations remain a deliberate opt-out.
    """
    ambient = {
        "context_intelligence_server_url": "${AMPLIFIER_CONTEXT_INTELLIGENCE_SERVER_URL:}",
        "context_intelligence_api_key": "${AMPLIFIER_CONTEXT_INTELLIGENCE_API_KEY:}",
    }
    for row in bundle.hooks:
        if row.get("module") != "hook-context-intelligence":
            continue
        config = row.setdefault("config", {})
        from .config import as_dict
        patches = [as_dict(item.get("config")) for section in ("modules", "config")
                   for item in (as_dict(settings.get(section)).get("hooks") or [])
                   if isinstance(item, dict) and item.get("module") == row["module"]]
        overrides = as_dict(settings.get("overrides"))
        patches.extend(as_dict(as_dict(overrides.get(key)).get("config")) for key in
                       (row["module"], row.get("id") or row.get("instance_id")) if key)
        scoped_legacy = any(any(key in patch for key in ambient) for patch in patches)
        identity = row.get("id") or row.get("instance_id") or row["module"]
        explicit_legacy = any(config.get(key) and config[key] != placeholder
                              for key, placeholder in ambient.items())
        if (identity in default_instances and scoped_legacy
                and not any("destinations" in patch for patch in patches)
                and config.get("destinations") == {}):
            # Scoped explicit legacy settings are applied next. Drop only the
            # host's empty default, not a nonempty selected destination map.
            config.pop("destinations", None)
        elif "destinations" not in config:
            if not scoped_legacy and not explicit_legacy:
                config["destinations"] = {}
        if not scoped_legacy and not explicit_legacy:
            for key, placeholder in ambient.items():
                if config.get(key) == placeholder:
                    config[key] = ""


class ComponentResolver:
    """Apply the same source rule when a dynamic child lazily adds a module."""
    def __init__(self, resolver, components):
        self.resolver, self.components = resolver, components

    def __getattr__(self, name):
        return getattr(self.resolver, name)

    def resolve(self, module_id, source_hint=None, profile_hint=None):
        hint = profile_hint if profile_hint is not None else source_hint
        selected = self.components.source(module_id, hint, installed=True)
        source = self.resolver.resolve(module_id, selected)
        from .context_source import equivalent_context_source
        return equivalent_context_source(module_id, selected, source)

    async def async_resolve(self, module_id, source_hint=None, profile_hint=None):
        hint = profile_hint if profile_hint is not None else source_hint
        selected = self.components.source(module_id, hint, installed=True)
        source = await self.resolver.async_resolve(module_id, selected)
        from .context_source import equivalent_context_source
        return equivalent_context_source(module_id, selected, source)
