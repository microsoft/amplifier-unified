#!/usr/bin/env python3
"""Collect real profile sources and prepare a locked, build-only wheel project.

Run collect with a disposable interpreter containing the exact stamped app wheel
and its ordinary runtime dependencies. This uses Foundation's collect-only
preparation: no chat, service, credential, or package installation is started.
The output is build evidence, never an installation or publication receipt.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager
import hashlib
import importlib.util
import importlib.metadata
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tomllib
import uuid
from urllib.parse import parse_qs, unquote, urlsplit, urlunsplit
from urllib.request import url2pathname

sys.path.insert(0, str(Path(__file__).resolve().parent))

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


def sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def git_spec(value):
    """Read a uv-locked Git identity; never resolve its moving selector here."""
    parsed = urlsplit(value)
    query = parse_qs(parsed.query)
    if (parsed.scheme != 'https' or parsed.username or parsed.password
            or not re.fullmatch('[a-f0-9]{40}', parsed.fragment)
            or set(query) - {'rev', 'tag', 'branch', 'subdirectory'}
            or any(len(items) != 1 for items in query.values())):
        raise ValueError('A build lock needs credential-free HTTPS Git sources at exact commits')
    refs = [query[key][0] for key in ('rev', 'tag', 'branch') if key in query]
    if len(refs) > 1:
        raise ValueError('Ambiguous Git selector in build lock')
    sub = query.get('subdirectory', [''])[0]
    if sub and (sub.startswith('/') or '\\' in sub or any(p in {'', '.', '..'} for p in sub.split('/'))):
        raise ValueError('Invalid locked package subdirectory')
    return {'url': urlunsplit((parsed.scheme, parsed.netloc, parsed.path, '', '')),
            'ref': refs[0] if refs else None, 'revision': parsed.fragment, 'subdirectory': sub}


def source_parts(uri):
    # Collection also serves ordinary released apps which do not contain the
    # packaged-runtime module. Parse build inputs without importing app policy.
    if not isinstance(uri, str) or not uri.startswith('git+https://'):
        raise ValueError('Build sources require credential-free HTTPS Git')
    base, _, fragment = uri.partition('#')
    parsed = urlsplit(base[4:])
    if (not parsed.hostname or parsed.username or parsed.password or parsed.query
            or not parsed.path or parsed.path == '/'
            or '@' in parsed.path and not all(parsed.path.rsplit('@', 1))):
        raise ValueError('Invalid build Git source')
    sub = ''
    if fragment:
        if not fragment.startswith('subdirectory=') or '&' in fragment:
            raise ValueError('Unsupported build Git fragment')
        sub = unquote(fragment[len('subdirectory='):])
        if (not sub or sub.startswith('/') or '\\' in sub or ':' in sub
                or any(p in {'', '.', '..'} for p in sub.split('/'))
                or any(ord(c) < 32 or ord(c) == 127 for c in sub)):
            raise ValueError('Invalid build Git subdirectory')
    repository, separator, ref = base[4:].rpartition('@')
    if not separator:
        repository, ref = base[4:], None
    return base, repository, ref, sub


def validate_configuration(document):
    """Read feature/source declarations, never a person's settings or accounts."""
    if (not isinstance(document, dict)
            or set(document) != {'schema_version', 'profiles', 'providers', 'behaviors'}
            or type(document['schema_version']) is not int or document['schema_version'] != 1):
        raise ValueError('Configuration needs only schema_version, profiles, providers and behaviors')
    profiles, providers, behaviors = (document[key] for key in ('profiles', 'providers', 'behaviors'))
    if (not isinstance(profiles, list) or not 1 <= len(profiles) <= 32
            or any(not isinstance(p, str) or not re.fullmatch('[a-z0-9][a-z0-9_-]{0,127}', p) for p in profiles)
            or len(set(profiles)) != len(profiles)):
        raise ValueError('Configuration needs unique named profiles')
    if not isinstance(providers, list) or not 1 <= len(providers) <= 64:
        raise ValueError('Configuration needs explicit provider source declarations')
    if not isinstance(behaviors, list) or len(behaviors) > 256:
        raise ValueError('Configuration needs a bounded enabled behavior list')
    def source(value):
        if (not isinstance(value, str) or len(value) > 2048
                or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)):
            raise ValueError('Configuration source must be a credential-free Git URI')
        return source_parts(value)
    modules = set()
    for row in providers:
        if (not isinstance(row, dict) or set(row) != {'module', 'source'}
                or not isinstance(row['module'], str)
                or not re.fullmatch('provider-[a-z0-9][a-z0-9-]{0,119}', row['module'])
                or row['module'] in modules):
            raise ValueError('Configuration needs unique provider modules and sources only')
        modules.add(row['module'])
        source(row['source'])
    identities = set()
    for uri in behaviors:
        _base, repository, _ref, sub = source(uri)
        identity = repository.removesuffix('.git'), sub
        if identity in identities:
            raise ValueError('Configuration repeats or conflicts with an enabled behavior')
        identities.add(identity)
    return {'schema_version': 1, 'profiles': list(profiles),
            'providers': [dict(row) for row in providers], 'behaviors': list(behaviors)}


def read_configuration(path, *, expected_sha256=None):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Runtime configuration must be an ordinary JSON file')
    with path.open('rb') as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Runtime configuration is too large')
    if expected_sha256 is not None and hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise ValueError('Runtime configuration differs from its producer binding')
    def unique(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError('Runtime configuration repeats a JSON field')
            value[key] = item
        return value
    return validate_configuration(json.loads(raw, object_pairs_hook=unique))


def configuration_settings(configuration, defaults):
    """Use ordinary composition, with no live connection or model request."""
    from amplifier_web.builtin_behaviors import app_behaviors, default_behavior_uri
    selected = {default_behavior_uri(uri) or uri for uri in configuration['behaviors']}
    settings = {'bundle': {'active': configuration['profiles'][0], 'app': configuration['behaviors']},
                'config': {'providers': [{**row, 'config': {'api_key': 'build-only-unused-placeholder'}}
                                         for row in configuration['providers']]},
                'web_bundles': {'excluded': [uri for uri in defaults if uri not in selected]}}
    if app_behaviors(settings) != configuration['behaviors']:
        raise ValueError('Configuration contains a retired or unclassified behavior')
    return settings


def configuration_coverage(configuration, observed, packages, app_behaviors):
    """Every requested input must reach the real collected sources/packages."""
    rows = {row['uri']: row for row in observed}
    for provider in configuration['providers']:
        uri = provider['source']
        row = rows.get(uri)
        _base, repository, _ref, sub = source_parts(uri)
        name = canonicalize_name('amplifier-module-' + provider['module'])
        if not row or not any(package['name'] == name
                              and source_parts(package['uri'])[1].removesuffix('.git') == repository.removesuffix('.git')
                              and package['revision'] == row['revision']
                              and package['subdirectory'] == sub for package in packages):
            raise ValueError('Declared provider was not collected as a source package: ' + provider['module'])
    for uri in configuration['behaviors']:
        if uri not in rows and uri not in app_behaviors:
            raise ValueError('Declared behavior was not captured by collection: ' + uri)


async def collect_provider_aliases(catalog, configuration, config, observed):
    """Prove shipped catalog selectors against already selected Git wheels.

    The resolver runs inside observe_sources, including its frozen override
    boundary. A catalog branch is never inferred from a wheel's commit URI.
    Explicit providers already have collected package identities; their newly
    selected sources need not match the producer interpreter's older wheel.
    """
    from amplifier_foundation.sources.resolver import SimpleSourceResolver
    declared = {row['module']: row['source'] for row in configuration['providers']}
    resolver = SimpleSourceResolver(cache_dir=config.registry_home / 'cache')
    aliases = []
    for module, uri in sorted(catalog.items()):
        if module in declared:
            continue
        name = canonicalize_name('amplifier-module-' + module)
        try:
            distribution = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue  # Do not add any absent optional provider to the closure.
        raw = distribution.read_text('direct_url.json')
        if not raw:
            continue  # Registry wheels do not prove an authored Git selector.
        direct = json.loads(raw)
        _base, repository, _ref, sub = source_parts(uri)
        vcs = direct.get('vcs_info', {})
        if direct.get('url', '').removesuffix('.git') != repository.removesuffix('.git'):
            continue  # A selected fork is not the catalog's implementation.
        revision = vcs.get('commit_id')
        if (canonicalize_name(distribution.metadata['Name']) != name or vcs.get('vcs') != 'git'
                or not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{40}', revision)
                or direct.get('subdirectory', '') != sub):
            raise ValueError('Selected provider lacks exact Git package provenance: ' + module)
        await resolver.resolve(uri)
        if observed.get(uri, {}).get('revision') != revision:
            raise ValueError('Catalog provider source differs from its selected wheel: ' + module)
        aliases.append({'module': module, 'uri': uri, 'package': name, 'revision': revision,
                        'repository': repository, 'subdirectory': sub})
    return aliases


async def collect_unversioned_main_aliases(config, observed, overrides, *, frozen=False):
    """Verify @main for unversioned Git sources at build time without runtime inference.

    Some authored behaviors omit @main (for example hooks-approval), while user
    source overrides commonly specify @main. Resolve @main inside observe_sources
    and bind it only when Git proves it resolves to the exact same commit.
    """
    from amplifier_foundation.sources.resolver import SimpleSourceResolver
    resolver = SimpleSourceResolver(cache_dir=config.registry_home / 'cache')
    existing = {source_parts(uri)[0] for uri in observed}
    checked, aliases = set(), []
    for row in list(observed.values()):
        base, repository, ref, _sub = source_parts(row['uri'])
        if ref is not None or base in checked:
            continue
        checked.add(base)
        main_uri = 'git+' + repository + '@main'
        if main_uri in existing:
            continue
        if frozen and main_uri not in overrides:
            continue
        try:
            await resolver.resolve(main_uri)
        except Exception:
            observed.pop(main_uri, None)
            continue
        resolved = observed.get(main_uri)
        if not resolved or resolved.get('revision') != row['revision']:
            observed.pop(main_uri, None)
            continue
        existing.add(main_uri)
        aliases.append({'source': base, 'uri': main_uri, 'revision': row['revision']})
    return aliases


def validate_overrides(document):
    if not isinstance(document, list):
        raise ValueError('Source overrides must be an explicit list')
    result = {}
    for row in document:
        if (not isinstance(row, dict) or set(row) != {'uri', 'revision', 'reason'}
                or not isinstance(row['reason'], str) or not row['reason'].strip()
                or not isinstance(row['revision'], str) or not re.fullmatch('[a-f0-9]{40}', row['revision'])):
            raise ValueError('Each candidate override needs its authored selector, exact commit, and reason')
        base, _repository, ref, sub = source_parts(row['uri'])
        if sub or base in result or ref and re.fullmatch('[a-f0-9]{40}', ref) and ref != row['revision']:
            raise ValueError('An override cannot change an authored immutable commit or duplicate a selector')
        result[base] = row
    return result


@contextmanager
def observe_sources(overrides, records, *, frozen=False):
    """Keep resolution and root-package discovery on one frozen selection."""
    from amplifier_foundation.modules import activator
    from amplifier_foundation.sources.resolver import SimpleSourceResolver
    original = SimpleSourceResolver.resolve
    original_declares = activator.bundle_root_declares_module

    def selected_source(uri):
        selected = uri
        if uri.startswith('git+https://'):
            base, repository, _ref, _sub = source_parts(uri)
            if frozen and base not in overrides:
                raise ValueError('Native collection encountered a source outside the frozen selection: ' + base)
            if base in overrides:
                selected = 'git+' + repository + '@' + overrides[base]['revision']
                if '#' in uri:
                    selected += '#' + uri.split('#', 1)[1]
        return selected

    def declares_module(bundle_path, module_sources, **kwargs):
        # Foundation's unrestricted root check uses the source's cache identity.
        # The authored moving ref is not the checkout used by this collector;
        # apply the same selection here, without fetching or adding other roots.
        return original_declares(bundle_path, (
            selected_source(source) if isinstance(source, str) else source
            for source in module_sources), **kwargs)

    async def resolve(self, uri, **kwargs):
        selected = selected_source(uri)
        result = await original(self, selected, **kwargs)
        if uri.startswith('git+https://'):
            root = Path(result.source_root).resolve()
            metadata = json.loads((root / '.amplifier_cache_meta.json').read_bytes())
            revision = metadata.get('commit')
            if not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{40}', revision):
                raise ValueError('Foundation resolution did not record an exact commit')
            selected_ref = source_parts(selected)[2]
            if selected_ref and re.fullmatch('[a-f0-9]{40}', selected_ref) and selected_ref != revision:
                raise ValueError('Foundation resolution changed an explicitly selected commit')
            if metadata.get('git_url', '').removesuffix('.git') != source_parts(uri)[1].removesuffix('.git'):
                raise ValueError('Resolved source changed repository identity')
            row = {'uri': uri, 'revision': revision, 'checkout': str(root)}
            prior = records.setdefault(uri, row)
            if prior != row:
                raise ValueError('An authored source changed during collection')
        return result

    SimpleSourceResolver.resolve = resolve
    activator.bundle_root_declares_module = declares_module
    try:
        yield
    finally:
        SimpleSourceResolver.resolve = original
        activator.bundle_root_declares_module = original_declares


@contextmanager
def collection_owner():
    """Create hosted Windows build state with the CI token user's ownership.

    Elevated runners otherwise inherit the Administrators group as owner. Use
    the existing hosted-native fixture's process-scoped owner context; never
    repair an existing directory or weaken the product's private-file checks.
    Normal local build processes keep their ordinary ownership unchanged.
    """
    if sys.platform != 'win32' or os.environ.get('GITHUB_ACTIONS') != 'true':
        yield
        return
    path = Path(__file__).resolve().parents[1] / 'tests/fixtures/manual_app_handoff_native.py'
    spec = importlib.util.spec_from_file_location('consumer_collection_windows_owner', path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    helper.require_ci()
    with helper.token_user_default_owner():
        yield


def collection_state(output):
    """Keep private Windows config off the runner's broadly shared work drive.

    The native private-file owner creates the root and children with explicit
    protected security. Changing a token's default owner does not establish a
    private DACL, nor make every existing RUNNER_TEMP ancestor acceptable.
    These sources remain available until the later materializer has consumed
    their recorded paths. A receipt records the exact separately-owned root.
    """
    output = Path(output)
    if sys.platform != 'win32':
        state, shared, workspace = (output / name for name in ('state', 'shared', 'workspace'))
        for path in (state, shared, workspace):
            path.mkdir()
        return state, shared, workspace
    from amplifier_web.windows_files import directory
    original = Path(os.environ['TEMP']).absolute()
    parent = original.resolve(strict=True)
    for path in (original, parent):
        for component in (*reversed(path.parents), path):
            info = component.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ValueError('Windows collection TEMP must not contain links or reparse points')
    if (original.stat().st_dev, original.stat().st_ino) != (parent.stat().st_dev, parent.stat().st_ino):
        raise ValueError('Windows collection TEMP changed while selecting its private root')
    root = parent / ('amplifier-collect-' + uuid.uuid4().hex)
    if root.exists():
        raise ValueError('Windows collection requires a new private root')
    with directory(root, owned_root=root, create=True):
        pass
    (output / 'private-state.json').write_text(json.dumps({
        'schema_version': 1, 'root': str(root), 'owner': 'consumer-build-collection',
        'retention': 'Keep through source materialization; only this new root is task-owned.'}, indent=2) + '\n')
    paths = tuple(root / name for name in ('state', 'shared', 'workspace'))
    for path in paths:
        with directory(path, owned_root=root, create=True):
            pass
    return paths


async def collect(**kwargs):
    with collection_owner():
        return await _collect(**kwargs)


async def _collect(*, app_wheel, source, target, output, profile=None, configuration=None, overrides=None, frozen=False):
    import amplifier_web
    from amplifier_web.app_release_artifacts import validate_stamp
    from amplifier_web.host.config import load_config, PRECONFIGURED_BUNDLES
    from amplifier_web.builtin_behaviors import DEFAULT_BEHAVIORS, resolve_builtin_behavior
    from amplifier_web.host.session import prepare_dependencies
    from amplifier_web.runtime_policy_reconciliation import Collector
    from amplifier_foundation.modules.batch import DependencyBatch
    # Import the shared builder only after selecting the installed app above;
    # its repository helper cannot substitute a source checkout for that app.
    from package_consumer_host import application_source, native_target, read_wheel

    app_wheel, output = Path(app_wheel).resolve(), Path(output).resolve()
    expected = application_source(read_wheel(app_wheel), source)
    installed = Path(amplifier_web.__file__).parent
    actual = validate_stamp(json.loads((installed / 'release-source.json').read_bytes()),
                            importlib.metadata.version('amplifier-unified'), source)
    if actual != expected or target != native_target() or sys.version_info[:2] != (3, 13):
        raise ValueError('Collect on the native target with Python 3.13 and the exact stamped app wheel installed')
    provider_catalog = json.loads((installed / 'provider_sources.json').read_bytes())
    if configuration is not None and profile is not None:
        raise ValueError('Choose a configuration or one profile, not both')
    configuration = validate_configuration(configuration if configuration is not None else {
        'schema_version': 1, 'profiles': [profile or 'work'],
        'providers': [{'module': 'provider-openai', 'source': provider_catalog['provider-openai']}],
        'behaviors': list(DEFAULT_BEHAVIORS)})
    if any(name not in PRECONFIGURED_BUNDLES for name in configuration['profiles']):
        raise ValueError('Collection requires built-in registered profiles')
    settings = configuration_settings(configuration, DEFAULT_BEHAVIORS)
    override_rows = validate_overrides(overrides or [])
    if output.exists():
        raise ValueError('Collection output must be a new task-owned directory')
    output.mkdir(parents=True)
    state, shared, workspace = collection_state(output)
    # JSON is YAML and preserves exact authored strings without interpolation.
    (shared / 'settings.yaml').write_text(json.dumps(settings) + '\n')
    keys = {key for key in os.environ if key.startswith(('AMPLIFIER_', 'UV_', 'PIP_'))}
    keys |= {'AMPLIFIER_WEB_HOME', 'AMPLIFIER_HOME', 'PYTHONDONTWRITEBYTECODE'}
    before = {key: os.environ.get(key) for key in keys}
    cwd, bytecode = Path.cwd(), sys.dont_write_bytecode
    observed, collector, batch, catalog = {}, Collector(), DependencyBatch(), {}
    try:
        for key in keys:
            os.environ.pop(key, None)
        os.environ.update(AMPLIFIER_WEB_HOME=str(state), AMPLIFIER_HOME=str(shared), PYTHONDONTWRITEBYTECODE='1')
        sys.dont_write_bytecode = True
        with observe_sources(override_rows, observed, frozen=frozen):
            for profile in configuration['profiles']:
                await prepare_dependencies(workspace, bundle=profile, dependency_batch=batch,
                    global_only=True, profile_catalog=catalog, source_policy_collector=collector)
                if not catalog.get(profile, {}).get('complete') or not catalog[profile].get('supportedLoop'):
                    raise ValueError('Declared profile was not prepared as a complete supported profile: ' + profile)
            provider_aliases = await collect_provider_aliases(provider_catalog, configuration,
                load_config(workspace, global_only=True), observed)
            await collect_unversioned_main_aliases(
                load_config(workspace, global_only=True), observed, override_rows, frozen=frozen)
        report = await collector.report(batch, load_config(workspace, global_only=True), allow_generated=True)
        if batch.installed or batch.install_count:
            raise ValueError('Collection unexpectedly installed dependencies')
        unused = set(override_rows) - {source_parts(uri)[0] for uri in observed}
        if unused and not frozen:
            raise ValueError('Candidate override did not match an actually authored source: ' + ', '.join(sorted(unused)))
        packages = []
        for name, path in sorted(batch.names.items()):
            path = Path(path).resolve()
            matches = [row for row in observed.values() if path.is_relative_to(Path(row['checkout']))]
            if not matches:
                raise ValueError('Collected package has no captured Git source: ' + name)
            row = matches[0]
            sub = path.relative_to(row['checkout']).as_posix()
            packages.append({'name': canonicalize_name(name), 'uri': source_parts(row['uri'])[0],
                             'revision': row['revision'], 'subdirectory': '' if sub == '.' else sub,
                             'manifest_sha256': sha256(path / 'pyproject.toml')})
        # The exact app-owned shell behavior is supplied by the stamped wheel,
        # not a fetch of Unified main. Record that separate source authority.
        app_behaviors = {}
        for uri in configuration['behaviors']:
            selected = resolve_builtin_behavior(uri)
            if selected == uri:
                continue
            parsed = urlsplit(selected)
            if parsed.scheme != 'file' or parsed.netloc or not parsed.fragment.startswith('subdirectory='):
                raise ValueError('Unclassified app-owned behavior')
            path = Path(url2pathname(parsed.path)) / unquote(parsed.fragment[len('subdirectory='):])
            if not path.resolve().is_relative_to(installed.resolve()):
                raise ValueError('App behavior is outside the installed application')
            app_behaviors[uri] = {'path': path.relative_to(installed).as_posix(), 'sha256': sha256(path)}
        configuration_coverage(configuration, observed.values(), packages, app_behaviors)
        runtime = tomllib.loads((installed / 'runtime_deps/pyproject.toml').read_text())
        record = {'schema_version': 1, 'app': {**expected, 'wheel': str(app_wheel), 'wheel_sha256': sha256(app_wheel)},
                  'target': target, 'profiles': configuration['profiles'], 'configuration': configuration,
                  'app_behaviors': app_behaviors, 'provider_catalog': provider_catalog,
                  'provider_catalog_sha256': sha256(installed / 'provider_sources.json'),
                  'provider_aliases': provider_aliases,
                  'build_state': {'state': str(state), 'shared': str(shared), 'workspace': str(workspace)},
                  'authored_sources': sorted(observed.values(), key=lambda r: r['uri']),
                  'source_overrides': list(override_rows.values()), 'frozen_sources': frozen, 'packages': packages,
                  'runtime_roots': runtime['project']['dependencies'],
                  'runtime_sources': runtime.get('tool', {}).get('uv', {}).get('sources', {}),
                  'profile_catalog': catalog, 'policy_report': report}
        (output / 'collection.json').write_text(json.dumps(record, indent=2) + '\n')
        return record
    finally:
        os.chdir(cwd)
        sys.dont_write_bytecode = bytecode
        for key, value in before.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def freeze_sources(record):
    """Portable exact authored selections shared by all native release builders."""
    result = {}
    for row in record['authored_sources']:
        base = source_parts(row['uri'])[0]
        selected = {'uri': base, 'revision': row['revision'],
                    'reason': 'Frozen authored source from the qualified application build collection.'}
        if base in result and result[base]['revision'] != row['revision']:
            raise ValueError('One authored source resolved differently within collection: ' + base)
        result[base] = selected
    rows = [result[key] for key in sorted(result)]
    validate_overrides(rows)
    if not rows:
        raise ValueError('A frozen native build needs actual authored source selections')
    return rows


def prepare_project(*, collection, seed_lock, output, bootstrap):
    """Use recorded profile choices plus the existing exact dependency lock."""
    collection, seed_lock, output = Path(collection).resolve(), Path(seed_lock).resolve(), Path(output).resolve()
    record = json.loads(collection.read_bytes())
    if record.get('schema_version') != 1:
        raise ValueError('Unsupported collection receipt')
    app = Path(record['app']['wheel'])
    if sha256(app) != record['app']['wheel_sha256']:
        raise ValueError('Collected application wheel changed')
    selected = {}
    for package in tomllib.loads(seed_lock.read_text())['package']:
        if 'git' in package.get('source', {}):
            name, spec = canonicalize_name(package['name']), git_spec(package['source']['git'])
            if name in selected and selected[name] != spec:
                raise ValueError('Seed lock has ambiguous platform Git choices: ' + name)
            selected[name] = spec
    for row in record['packages']:
        _base, repository, ref, _sub = source_parts(row['uri'])
        selected[row['name']] = {'url': repository, 'ref': ref, 'revision': row['revision'], 'subdirectory': row['subdirectory']}
    for name, authored in record['runtime_sources'].items():
        spec = selected.get(canonicalize_name(name))
        if (not spec or spec['url'].removesuffix('.git') != authored['git'].removesuffix('.git')
                or spec['subdirectory'] != authored.get('subdirectory', '')):
            raise ValueError('Seed lock does not bind an ordinary runtime source: ' + name)
    roots = [*record['runtime_roots'], *(row['name'] for row in record['packages'])]
    for value in bootstrap:
        req = Requirement(value)
        if req.url or not re.fullmatch(r'==[^,*]+', str(req.specifier)):
            raise ValueError('Bootstrap distributions must use an explicit exact version')
    overrides = []
    for name, spec in sorted(selected.items()):
        uri = 'git+' + spec['url'] + '@' + spec['revision']
        if spec['subdirectory']:
            uri += '#subdirectory=' + spec['subdirectory']
        overrides.append(name + ' @ ' + uri)
    if output.exists():
        raise ValueError('Build project output must be new')
    output.mkdir(parents=True)
    text = ('[project]\nname="consumer-runtime-build-inputs"\nversion="0.0.0"\nrequires-python=">=3.13,<3.14"\n'
            + 'dependencies=' + json.dumps(['amplifier-unified @ ' + app.as_uri(), *bootstrap, *roots], indent=2)
            + '\n[tool.uv]\nno-build-package=["amplifier-core"]\noverride-dependencies=' + json.dumps(overrides, indent=2) + '\n')
    (output / 'pyproject.toml').write_text(text)
    shutil.copyfile(seed_lock, output / 'uv.lock')
    receipt = {'schema_version': 1, 'collection': str(collection), 'collection_sha256': sha256(collection),
               'seed_lock_sha256': sha256(seed_lock), 'project_sha256': sha256(output / 'pyproject.toml'),
               'git_selections': selected, 'bootstrap': bootstrap}
    if 'configuration' in record:
        receipt['configuration'] = validate_configuration(record['configuration'])
    (output / 'consumer-inputs.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    c = commands.add_parser('collect')
    c.add_argument('--app-wheel', type=Path, required=True)
    c.add_argument('--source', required=True)
    c.add_argument('--target', required=True)
    feature = c.add_mutually_exclusive_group()
    feature.add_argument('--profile', help='Collect one built-in profile (default: work)')
    feature.add_argument('--configuration', type=Path, help='Credential-free profiles, provider sources and enabled behaviors')
    c.add_argument('--output', type=Path, required=True)
    c.add_argument('--source-overrides', type=Path)
    c.add_argument('--frozen', action='store_true', help='Require every authored Git selector to be present in the shared exact selection')
    f = commands.add_parser('freeze')
    f.add_argument('--collection', type=Path, required=True)
    f.add_argument('--output', type=Path, required=True)
    p = commands.add_parser('project')
    p.add_argument('--collection', type=Path, required=True)
    p.add_argument('--seed-lock', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--bootstrap', action='append', required=True, help='Exact distributions included by private Python, e.g. pip==26.3')
    args = vars(parser.parse_args()); command = args.pop('command')
    if command == 'collect':
        path = args.pop('source_overrides')
        args['overrides'] = json.loads(path.read_bytes()) if path else []
        path = args['configuration']
        args['configuration'] = read_configuration(path) if path else None
        result = asyncio.run(collect(**args))
        print(json.dumps({'sources': len(result['authored_sources']), 'packages': len(result['packages']), 'output': str(args['output'])}))
    elif command == 'freeze':
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        rows = freeze_sources(json.loads(args['collection'].read_bytes()))
        with args['output'].open('x') as stream:
            stream.write(json.dumps(rows, indent=2) + '\n')
        print(json.dumps({'sources': len(rows), 'output': str(args['output'])}))
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        prepare_project(**args)
        print(json.dumps({'project': str(args['output']), 'next': 'Resolve this explicit build project with uv lock; materialize only its locked inputs.'}))


if __name__ == '__main__':
    main()
