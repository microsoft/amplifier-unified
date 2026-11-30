#!/usr/bin/env python3
"""Qualify a complete supplement against an unchanged retained worker profile.

The only profile translation is the audited replacement of private directory
locators by exact public source checkouts. Acquisition happens on a hosted runner;
the subsequent ordinary lock/sync has empty caches and denied package indexes.
No service, provider, conversation, application pointer or release is invoked.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import tomllib
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windows_dependency_delivery as base
from materialize_consumer_inputs import acquire_checkout, build_environment, git_spec
from retained_dependency_inputs import merge_registry_wheels, backend_source_records
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from package_consumer_host import read_wheel

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / 'tests/fixtures/retained_windows_runtime'


def relative(value):
    if (not isinstance(value, str) or not value or '\\' in value or ':' in value
            or value.startswith('/') or any(p in ('', '.', '..') for p in value.split('/'))):
        raise ValueError('A retained source needs an ordinary relative path')
    return PurePosixPath(value)


def read_fixture(folder):
    receipt = json.loads((folder / 'input-receipt.json').read_bytes())
    base.verify_inputs(folder, receipt['files'] | {'input-receipt.json': base.digest(folder / 'input-receipt.json')})
    project = tomllib.loads((folder / 'pyproject.toml').read_text())
    lock = tomllib.loads((folder / 'uv.lock').read_text())
    bindings = json.loads((folder / 'retained-source-bindings.json').read_bytes())['bindings']
    expected = {}
    for row in bindings:
        repository = row['repository']
        parsed = urlsplit(repository)
        if (parsed.scheme != 'https' or parsed.hostname != 'github.com' or parsed.username or parsed.password
                or parsed.query or parsed.fragment or not re.fullmatch('/(?:microsoft|bkrabach)/[A-Za-z0-9_.-]+', parsed.path)):
            raise ValueError('Retained source must be a verified public repository')
        base.exact(row['revision'])
        checkout, directory = relative(row['checkout']), relative(row['directory'])
        sub = PurePosixPath(row['subdirectory']) if row['subdirectory'] else PurePosixPath()
        if row['subdirectory']:
            relative(row['subdirectory'])
        if len(checkout.parts) != 2 or checkout.parts[0] != 'retained-sources' or directory != checkout / sub:
            raise ValueError('Retained package escaped its exact checkout')
        key = (canonicalize_name(row['package']), row['version'], directory.as_posix())
        if key in expected:
            raise ValueError('Duplicate retained source binding')
        expected[key] = row
    actual = {(canonicalize_name(p['name']), p['version'], p['source']['directory'])
              for p in lock['package'] if 'directory' in p.get('source', {})}
    if actual != set(expected):
        raise ValueError('Every retained directory package must have exactly one original source binding')
    commands = json.loads((folder / 'command-shape.json').read_bytes())
    selectors = commands['upgradeRefreshPackages']
    if (selectors != sorted(set(selectors)) or not selectors
            or any(not re.fullmatch('[a-z0-9]+(?:-[a-z0-9]+)*', p) for p in selectors)):
        raise ValueError('Invalid canonical update package selectors')
    declared = project.get('tool', {}).get('uv', {}).get('sources', {})
    if set(selectors) != set(declared):
        raise ValueError('Canonical runtime-environment update must select the original moving sources')
    return receipt, project, lock, bindings, commands


def prepare_project(folder, target, bindings, cache):
    target.mkdir(exist_ok=False)
    for name in ('pyproject.toml', 'uv.lock'):
        shutil.copyfile(folder / name, target / name)
    created = {}
    for row in bindings:
        key = (row['repository'], row['revision'])
        destination = target / row['checkout']
        if destination in created:
            if created[destination] != key:
                raise ValueError('A retained checkout has conflicting source identities')
            continue
        checkout = acquire_checkout(*key, cache)
        actual = base.run(['git', '-C', checkout, 'rev-parse', 'HEAD'], capture=True).strip()
        if actual != row['revision']:
            raise ValueError('Retained checkout changed its immutable revision')
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(checkout, destination)
        created[destination] = key
    for row in bindings:
        if not (target / row['directory'] / 'pyproject.toml').is_file():
            raise ValueError('Retained package declaration missing from exact original source')


def lock_command(uv, project, commands):
    result = [uv, 'lock', '--project', project, '--python', '3.13']
    for package in commands['upgradeRefreshPackages']:
        result.extend(['--upgrade-package', package, '--refresh-package', package])
    return result


def sync_command(uv, project):
    return [uv, 'sync', '--locked', '--project', project, '--python', '3.13']


def git_identities(lock):
    return {p['name']: git_spec(p['source']['git']) for p in lock['package'] if 'git' in p.get('source', {})}


def verify_selected(lock, expected):
    observed = {}
    for spec in git_identities(lock).values():
        name = spec['url'].removesuffix('.git').rsplit('/', 1)[-1]
        observed.setdefault(name, set()).add(spec['revision'])
    for name, revision in expected.items():
        if observed.get(name) != {revision}:
            raise ValueError('Retained worker resolved a different accepted component: ' + name)


def verify_installed(project, rows):
    installed = {canonicalize_name(row['name']): row for row in rows}
    requirements = list(project['project']['dependencies'])
    for group in project['tool']['uv']['default-groups']:
        requirements.extend(project['dependency-groups'][group])
    expected = []
    for text in requirements:
        requirement = Requirement(text)
        if requirement.marker and not requirement.marker.evaluate():
            continue
        name = canonicalize_name(requirement.name)
        if name not in installed or (requirement.specifier and installed[name]['version'] not in requirement.specifier):
            raise ValueError('Configured retained requirement was not installed: ' + name)
        expected.append(name)
    return sorted(set(expected))


def copy_base(folder, output, receipt, source, version):
    matches = [p for p in folder.rglob('qualification.json') if base.digest(p) == receipt['base']['qualificationSha256']]
    if len(matches) != 1:
        raise ValueError('Expected the one exact previously qualified base delivery')
    proof = json.loads(matches[0].read_bytes())
    if (proof.get('ok') is not True or proof.get('source') != source or proof.get('version') != version
            or proof.get('producerSource') != receipt['base']['producerSource']):
        raise ValueError('Base qualification identity changed')
    original = matches[0].parent / 'delivery'
    base.verify_inputs(original, proof['files'])
    shutil.copytree(original, output)
    return proof



SUPPLEMENT = {'run': '46402040840', 'producerSource': 'a45194afbbe0e60cc28b6cd2e8d9bedc4af8035e',
              'qualificationSha256': 'ce8d689d5813bd5697cb769e638369e7252ce9efff6ddf301ee6d88e3f1bb660'}


def reuse_supplement(folder, output, wheel):
    matches = [p for p in folder.rglob('qualification.json') if base.digest(p) == SUPPLEMENT['qualificationSha256']]
    if len(matches) != 1:
        raise ValueError('Expected the exact original retained-profile qualification')
    proof = json.loads(matches[0].read_bytes())
    if (proof.get('ok') is not True or proof.get('kind') != 'retained-profile-supplement'
            or proof.get('producerSource') != SUPPLEMENT['producerSource']):
        raise ValueError('Retained qualification source differs')
    original = matches[0].parent / 'delivery'
    base.verify_inputs(original, proof['files'])
    prior = read_wheel(original / 'amplifier_unified-0.137.1-py3-none-any.whl')
    if (sorted(map(str, prior.requirements)) != sorted(map(str, wheel.requirements))
            or prior.requires_python != wheel.requires_python or prior.extras != wheel.extras
            or base.wheel_runtime(prior.path) != base.wheel_runtime(wheel.path)):
        raise ValueError('New application declarations require a separately acquired dependency closure')
    shutil.copytree(original, output)
    if (output / wheel.path.name).exists():
        raise ValueError('Product qualification requires a distinct new application wheel')
    shutil.copyfile(wheel.path, output / wheel.path.name)
    return proof, output / prior.path.name


def product_probe(python, phase, *, fixture, project, output, previous_wheel, source, env):
    base.run([python, '-B', '-I', ROOT / 'scripts/windows_registry_product_probe.py', phase,
              '--fixture', fixture, '--project', project, '--output', output,
              '--previous-wheel', previous_wheel, '--source', source], env=env)


def merge_files(source, destination):
    for path in source.iterdir():
        if not path.is_file() or path.is_symlink():
            raise ValueError('Expected ordinary acquired wheel files')
        target = destination / path.name
        if target.exists():
            if target.is_symlink() or base.digest(target) != base.digest(path):
                raise ValueError('Supplement would replace different original dependency bytes')
        else:
            with target.open('xb') as out, path.open('rb') as inp:
                shutil.copyfileobj(inp, out)


def build(args):
    if sys.platform != 'win32' or base.native_target() != 'windows-x86_64' or sys.version_info[:2] != (3, 13):
        raise ValueError('This qualification requires native Windows x64 Python3.13')
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise ValueError('Run only in the owned hosted workflow')
    receipt, project_config, baseline, bindings, commands = read_fixture(FIXTURE)
    expected = {'amplifier-bundle-context-managed': args.context_source,
                'amplifier-module-loop-streaming': args.streaming_source}
    if expected != receipt['expectedComponents']:
        raise ValueError('Accepted components differ from retained-profile selection')
    wheel = base.application_wheel(args.distributions, args.source)
    if str(wheel.version) != args.version:
        raise ValueError('Published application version differs')
    output = args.output.resolve()
    output.mkdir(exist_ok=False)
    delivery = output / 'delivery'
    if args.reuse_retained:
        original, previous_wheel = reuse_supplement(args.base_artifact, delivery, wheel)
    else:
        original = copy_base(args.base_artifact, delivery, receipt, args.source, args.version)
    base.save(output / 'base-qualification.json', original)
    base.save(output / 'retained-input-receipt.json', receipt)
    base.save(output / 'canonical-command-shape.json', commands)
    if not args.reuse_retained:
        shutil.copytree(FIXTURE, delivery / 'retained-profile')
    elif base.digest(delivery / 'retained-profile/input-receipt.json') != base.digest(FIXTURE / 'input-receipt.json'):
        raise ValueError('Retained profile changed after the original qualification')
    uv = shutil.which(args.uv)
    if not uv:
        raise ValueError('The pinned build uv is unavailable')
    env = build_environment()
    source_cache = output / 'exact-source-checkouts'
    if args.reuse_retained:
        acquisition_lock = tomllib.loads((delivery / 'retained-acquisition.lock').read_text())
        verify_selected(acquisition_lock, expected)
    else:
        acquire = output / 'retained-acquisition'
        prepare_project(FIXTURE, acquire, bindings, source_cache)
        online_env = {**env, 'UV_CACHE_DIR': str(output / 'acquisition-cache')}
        base.run(lock_command(uv, acquire, commands), env=online_env)
        acquisition_lock = tomllib.loads((acquire / 'uv.lock').read_text())
        verify_selected(acquisition_lock, expected)
        shutil.copyfile(acquire / 'uv.lock', delivery / 'retained-acquisition.lock')
        # All marker branches, not only installed Windows distributions, supply
        # their original registry metadata. No foreign wheel is installed here.
        base.save(delivery / 'retained-registry-wheels.json', {
            'lockSha256': base.digest(acquire / 'uv.lock'),
            'wheels': merge_registry_wheels(acquisition_lock, delivery / 'wheelhouse')})
        backend = output / 'retained-backends'
        backend.mkdir()
        sources = backend_source_records(acquisition_lock, bindings, acquire, source_cache)
        base.save(backend / 'runtime-sources.json', {'sources': sources})
        (backend / 'delivery').mkdir()
        base.locked_backend_wheels(uv, backend, backend, wheel.path, online_env)
        merge_files(backend / 'delivery/build-wheels', delivery / 'build-wheels')
        for name in ('build-backends.json', 'build-backends.lock'):
            shutil.copyfile(backend / 'delivery' / name, delivery / ('retained-' + name))
        # Observe a real online sync too, after preserving its resolved original
        # lock; it does not substitute for the fresh, blocked-index proof below.
        base.run(sync_command(uv, acquire), env=online_env)
        rows = json.loads(base.run([acquire / '.venv/Scripts/python.exe', '-B', '-I', '-c', base.PROBE], capture=True, env=online_env))
        verify_installed(project_config, rows)
        base.installed_components(rows, expected)
        base.save(output / 'retained-acquisition-installed.json', rows)
    inventory = {p.relative_to(delivery).as_posix(): base.digest(p) for p in delivery.rglob('*') if p.is_file()}
    if any(inventory.get(name) != digest for name, digest in original['files'].items()):
        raise ValueError('Supplement changed original base delivery bytes')
    guard = counter = None
    try:
        counter = base.DeniedConnections()
        guard = base.package_guard(output)
        fresh = output / 'qualification'
        fresh.mkdir()
        config = fresh / 'uv.toml'
        config.write_text('no-index=true\nfind-links=' + json.dumps([str(delivery / 'wheelhouse'), str(delivery / 'build-wheels')]) + '\n')
        test_env = {k: v for k, v in env.items() if not k.lower().endswith('_proxy')}
        test_env.update(UV_CONFIG_FILE=str(config), UV_NO_INDEX='1', PIP_NO_INDEX='1',
                        UV_CACHE_DIR=str(fresh / 'app-cache'), UV_TOOL_DIR=str(fresh / 'tools'),
                        UV_TOOL_BIN_DIR=str(fresh / 'bin'), UV_PYTHON_DOWNLOADS='never')
        probe = '''import socket,json,urllib.request
out={}
for name in %r:
 addresses=sorted({r[4][0] for r in socket.getaddrinfo(name,443)})
 assert addresses and set(addresses)<={'127.0.0.1','::1'}
 try: urllib.request.build_opener(urllib.request.ProxyHandler({})).open('https://'+name+'/',timeout=3)
 except Exception as e: out[name]={'addresses':addresses,'refused':type(e).__name__}
 else: raise AssertionError('Package domain unexpectedly reachable')
print(json.dumps(out))''' % (base.PACKAGES,)
        base.save(output / 'package-domain-probe.json', json.loads(base.run([sys.executable, '-B', '-I', '-c', probe], capture=True, env=test_env)))
        counter.phase = 'installation'
        base.run([uv, 'tool', 'install', '--force', '--upgrade', '--refresh', '--python', sys.executable,
                  delivery / wheel.path.name], env=test_env, cwd=fresh)
        app_python = fresh / 'tools/amplifier-unified/Scripts/python.exe'
        base.save(output / 'ordinary-app-capabilities.json', base.probe_candidate(app_python, output, version=args.version, env=test_env))
        stamp = json.loads(base.run([app_python, '-B', '-I', '-c',
            'import amplifier_web;from pathlib import Path;print((Path(amplifier_web.__file__).parent/"release-source.json").read_text())'], capture=True, env=test_env))
        if stamp.get('revision') != args.source:
            raise ValueError('The installed application source changed')
        base.run([uv, 'pip', 'check', '--python', app_python], env=test_env)
        test_env['UV_CACHE_DIR'] = str(fresh / 'worker-cache')
        worker = fresh / 'retained-worker'
        prepare_project(FIXTURE, worker, bindings, source_cache)
        product = output / 'product-qualification'
        if args.reuse_retained:
            product.mkdir()
            product_probe(app_python, 'prepare', fixture=FIXTURE, project=worker, output=product,
                          previous_wheel=previous_wheel, source=args.source, env=test_env)
        base.run(lock_command(uv, worker, commands), env=test_env)
        if args.reuse_retained:
            product_probe(app_python, 'lock', fixture=FIXTURE, project=worker, output=product,
                          previous_wheel=previous_wheel, source=args.source, env=test_env)
        resolved = tomllib.loads((worker / 'uv.lock').read_text())
        if git_identities(resolved) != git_identities(acquisition_lock):
            raise ValueError('Git sources changed between acquisition and offline qualification')
        verify_selected(resolved, expected)
        base.run(sync_command(uv, worker), env=test_env)
        worker_python = worker / '.venv/Scripts/python.exe'
        rows = json.loads(base.run([worker_python, '-B', '-I', '-c', base.PROBE], capture=True, env=test_env))
        if args.reuse_retained:
            product_probe(app_python, 'installed', fixture=FIXTURE, project=worker, output=product,
                          previous_wheel=previous_wheel, source=args.source, env=test_env)
        installed_requirements = verify_installed(project_config, rows)
        base.installed_components(rows, expected)
        base.run([uv, 'pip', 'check', '--python', worker_python], env=test_env)
        base.save(output / 'worker-installed.json', rows)
        base.save(output / 'worker-resolved-sources.json', git_identities(resolved))
        shutil.copyfile(worker / 'uv.lock', output / 'retained-offline-resolved.lock')
        counter.prove_unused()
        base.verify_inputs(delivery, inventory)
        base.save(output / 'qualification.json', {
            'ok': True, 'kind': 'retained-profile-product' if args.reuse_retained else 'retained-profile-supplement', 'source': args.source, 'version': args.version,
            'producerSource': base.run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture=True).strip(),
            'target': base.native_target(), 'python': sys.version, 'uv': base.run([uv, '--version'], capture=True).strip(),
            'appWheelSha256': wheel.sha256, 'selectedComponents': expected,
            'base': SUPPLEMENT if args.reuse_retained else receipt['base'], 'baseFilesUnchanged': True,
            **({'productLayer': {phase: {'path': 'product-qualification/product-'+phase+'.json',
                   'sha256': base.digest(product/('product-'+phase+'.json'))} for phase in ('prepare','lock','final')}} if args.reuse_retained else {}),
            'retainedInputReceiptSha256': base.digest(FIXTURE / 'input-receipt.json'),
            'workerDeclarationSha256': base.digest(FIXTURE / 'pyproject.toml'),
            'workerBaselineLockSha256': base.digest(FIXTURE / 'uv.lock'),
            'workerAcquisitionLockSha256': base.digest(delivery / 'retained-acquisition.lock'),
            'workerResolvedLockSha256': base.digest(worker / 'uv.lock'),
            'configuredRequirementsInstalled': installed_requirements,
            'ordinaryAppInstall': True, 'lockedWorkerInstall': True, 'freshCaches': True,
            'noIndex': True, 'packageDomainInstallationConnections': 0,
            'paidInference': False, 'serviceStarted': False,
            'limits': 'Hosted exact-domain resolver block; actual device intake uses user package-client no-index, not an OS egress block. Original argv source-reconstructed, not captured.',
            'files': inventory})
    finally:
        try:
            if counter:
                base.save(output / 'package-domain-connections-final.json', counter.counts)
            if guard:
                base.restore_guard(guard, output)
        finally:
            if counter:
                counter.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('distributions', 'base-artifact', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('source', 'version', 'context-source', 'streaming-source'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--uv', default='uv')
    parser.add_argument('--reuse-retained', action='store_true')
    build(parser.parse_args())


if __name__ == '__main__':
    main()
