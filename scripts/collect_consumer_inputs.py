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
    """Instrument the actual resolver in this one-purpose build subprocess."""
    from amplifier_foundation.sources.resolver import SimpleSourceResolver
    original = SimpleSourceResolver.resolve

    async def resolve(self, uri):
        selected = uri
        if uri.startswith('git+https://'):
            base, repository, _ref, _sub = source_parts(uri)
            if frozen and base not in overrides:
                raise ValueError('Native collection encountered a source outside the frozen selection: ' + base)
            if base in overrides:
                selected = 'git+' + repository + '@' + overrides[base]['revision']
                if '#' in uri:
                    selected += '#' + uri.split('#', 1)[1]
        result = await original(self, selected)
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
    try:
        yield
    finally:
        SimpleSourceResolver.resolve = original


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


async def _collect(*, app_wheel, source, target, output, profile='work', overrides=None, frozen=False):
    import amplifier_web
    from amplifier_web.app_release_artifacts import validate_stamp
    from amplifier_web.host.config import load_config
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
    if not re.fullmatch('[a-z0-9][a-z0-9_-]{0,127}', profile):
        raise ValueError('Use a named built-in profile')
    override_rows = validate_overrides(overrides or [])
    if output.exists():
        raise ValueError('Collection output must be a new task-owned directory')
    output.mkdir(parents=True)
    state, shared, workspace = collection_state(output)
    # This configuration has no live account. Preparation does not call it.
    (shared / 'settings.yaml').write_text('bundle:\n  active: ' + profile + '''
config:
  providers:
    - module: provider-openai
      source: git+https://github.com/microsoft/amplifier-module-provider-openai@main
      config:
        api_key: build-only-unused-placeholder
        default_model: gpt-4.1-mini
''')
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
            await prepare_dependencies(workspace, bundle=profile, dependency_batch=batch,
                global_only=True, profile_catalog=catalog, source_policy_collector=collector)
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
        runtime = tomllib.loads((installed / 'runtime_deps/pyproject.toml').read_text())
        record = {'schema_version': 1, 'app': {**expected, 'wheel': str(app_wheel), 'wheel_sha256': sha256(app_wheel)},
                  'target': target, 'profiles': [profile],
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
    (output / 'consumer-inputs.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    c = commands.add_parser('collect')
    c.add_argument('--app-wheel', type=Path, required=True)
    c.add_argument('--source', required=True)
    c.add_argument('--target', required=True)
    c.add_argument('--profile', default='work')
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
