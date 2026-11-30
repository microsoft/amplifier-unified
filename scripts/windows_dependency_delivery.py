#!/usr/bin/env python3
"""Export ordinary updater inputs, not an installer or application generation.

Only the exact published app is installed into disposable native build folders.
The existing profile collector/materializer owns dependency selection. A second
empty-cache installation proves registry wheels and Git build backends are local.
No service, chat, credential, app pointer, setup executable, or release is created.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(1, str(ROOT))
from build_consumer_candidate import application_wheel, collector_project, qualified_host_inputs
from collect_consumer_inputs import freeze_sources, prepare_project
from materialize_consumer_inputs import (build_environment, download_wheel, git_spec, native_wheel,
                                        materialize, select_packages)
from package_consumer_host import digest, native_target

PACKAGES = ('pypi.org', 'pypi.python.org', 'files.pythonhosted.org')
PROBE = '''import importlib.metadata as m,json
rows=[]
for d in m.distributions():
 raw=d.read_text('direct_url.json')
 rows.append({'name':d.metadata['Name'],'version':d.version,'direct_url':json.loads(raw) if raw else None})
print(json.dumps(rows))'''


def save(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


class DeniedConnections:
    """Count attempted HTTPS connects to the denied names without reading data."""
    def __init__(self, port=443):
        self.phase = 'control'
        self.counts = {'control': 0, 'installation': 0}
        self.sockets, self.threads = [], []
        self.stop = threading.Event()
        try:
            for family, address in ((socket.AF_INET, '127.0.0.1'), (socket.AF_INET6, '::1')):
                server = socket.socket(family)
                self.sockets.append(server)
                if family == socket.AF_INET6:
                    server.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                server.bind((address, port))
                server.listen()
                server.settimeout(.2)
                thread = threading.Thread(target=self._accept, args=(server,), daemon=True)
                thread.start()
                self.threads.append(thread)
        except BaseException:
            self.close()
            raise

    def _accept(self, server):
        while not self.stop.is_set():
            try:
                connection, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            self.counts[self.phase] += 1
            connection.close()  # No bytes, URLs, credentials or TLS interception.

    def close(self):
        self.stop.set()
        for server in self.sockets:
            server.close()
        for thread in self.threads:
            thread.join(2)

    def prove_unused(self):
        if self.counts['control'] < len(PACKAGES) or self.counts['installation'] != 0:
            raise ValueError('Package-domain attempt counter did not prove zero installation requests')


def run(argv, *, env=None, cwd=None, capture=False, timeout=900):
    result = subprocess.run(list(map(str, argv)), env=env, cwd=cwd, timeout=timeout,
                            text=True, encoding='utf-8', errors='replace',
                            stdout=subprocess.PIPE if capture else sys.stderr,
                            stderr=sys.stderr, check=True)
    return result.stdout if capture else None


def exact(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{40}', value):
        raise ValueError('Expected a full immutable source revision')
    return value


def wheel_runtime(wheel):
    with zipfile.ZipFile(wheel) as archive:
        raw = archive.read('amplifier_web/runtime_deps/pyproject.toml')
    if len(raw) > 128 * 1024:
        raise ValueError('Runtime declaration exceeds its bound')
    tomllib.loads(raw.decode('utf-8'))
    return raw.decode('utf-8')


def require_components(collection, seed_lock, *, context_source, streaming_source):
    wanted = {'amplifier-bundle-context-managed': exact(context_source),
              'amplifier-module-loop-streaming': exact(streaming_source)}
    observed = {}
    for row in collection['authored_sources']:
        from collect_consumer_inputs import source_parts
        _, repository, _, _ = source_parts(row['uri'])
        observed.setdefault(repository.removesuffix('.git').rsplit('/', 1)[-1], set()).add(row['revision'])
    for package in tomllib.loads(Path(seed_lock).read_text())['package']:
        if 'git' in package.get('source', {}):
            spec = git_spec(package['source']['git'])
            observed.setdefault(spec['url'].removesuffix('.git').rsplit('/', 1)[-1], set()).add(spec['revision'])
    for repository, revision in wanted.items():
        if observed.get(repository) != {revision}:
            raise ValueError('Collected source differs from the accepted selection: ' + repository)
    return wanted


def backend_requirements(inputs):
    """Read original selected Git package declarations; never guess backend pins."""
    requirements, evidence = set(), []
    for row in json.loads((inputs / 'runtime-sources.json').read_bytes())['sources']:
        checkout = Path(row['checkout']).resolve()
        for package in row['packages']:
            path = (checkout / package['path'] / 'pyproject.toml').resolve()
            if not path.is_relative_to(checkout) or path.is_symlink():
                raise ValueError('Backend declaration escaped its selected source')
            config = tomllib.loads(path.read_text())
            values = config.get('build-system', {}).get('requires')
            if not isinstance(values, list) or not values or not all(isinstance(v, str) for v in values):
                raise ValueError('Selected Git package has no explicit build requirements')
            requirements.update(values)
            evidence.append({'source': row['uri'], 'revision': row['revision'],
                             'package': package['path'], 'sha256': digest(path), 'requires': values})
    if not requirements:
        raise ValueError('Expected selected Git build dependencies')
    return sorted(requirements), evidence


def locked_backend_wheels(uv, inputs, output, app, env):
    requirements, evidence = backend_requirements(inputs)
    project = output / 'backend-project'
    project.mkdir()
    (project / 'pyproject.toml').write_text(
        '[project]\nname="updater-backend-inputs"\nversion="0"\nrequires-python=">=3.13,<3.14"\n'
        + 'dependencies=' + json.dumps(requirements) + '\n', encoding='utf-8')
    run([uv, '--no-config', '--no-python-downloads', 'lock', '--python', sys.executable,
         '--project', project], env=env)
    run([uv, '--no-config', '--no-python-downloads', 'sync', '--locked', '--no-dev',
         '--no-install-project', '--project', project, '--python', sys.executable], env=env)
    python = project / '.venv/Scripts/python.exe'
    rows = json.loads(run([python, '-B', '-I', '-c', PROBE], capture=True, env=env))
    selected = select_packages(tomllib.loads((project / 'uv.lock').read_text()), rows, app_wheel=app)
    destination = output / 'delivery/build-wheels'
    destination.mkdir()
    receipts = {}
    for package in selected:
        if set(package['source']) != {'registry'}:
            raise ValueError('Build backend must have an original registry wheel')
        receipts[package['name']] = download_wheel(package, destination)
    save(output / 'delivery/build-backends.json', {'declarations': evidence, 'wheels': receipts})
    shutil.copyfile(project / 'uv.lock', output / 'delivery/build-backends.lock')


def locked_resolver_wheels(lock_path, destination):
    """Retain original registry metadata for every universal-lock branch.

    Materialization exports the installed native runtime. Ordinary uv lock also
    reads dependencies behind other environment markers, even when sync will
    not install them here. Acquire those original locked wheels, never invent
    metadata or narrow the worker's resolution environments to hide a branch.
    """
    receipts = []
    for package in tomllib.loads(Path(lock_path).read_text())['package']:
        if set(package.get('source', {})) != {'registry'}:
            continue
        name, locked = native_wheel(package)
        path = destination / name
        retained = path.exists()
        if retained:
            if path.is_symlink() or not path.is_file() or digest(path) != locked['hash'][7:]:
                raise ValueError('Exported registry wheel differs from its acquisition lock')
        else:
            download_wheel(package, destination)
        receipts.append({'name': package['name'], 'version': package['version'],
                         'file': name, 'sha256': locked['hash'][7:],
                         'url': locked['url'], 'alreadyMaterialized': retained})
    return {'lockSha256': digest(lock_path), 'wheels': receipts}


def prepare_worker_project(delivery, project):
    # Match runtime_environment.stage: carry a prior lock, including its registry
    # URLs, then let ordinary no-index resolution move to the local flat index.
    # Copy both inputs so qualification never rewrites the exported originals.
    project.mkdir()
    shutil.copyfile(delivery / 'worker-project.toml', project / 'pyproject.toml')
    shutil.copyfile(delivery / 'uv.lock', project / 'uv.lock')


def package_guard(output):
    """Finite hosted-runner exact-domain guard, restored byte-for-byte in finally."""
    path = Path(os.environ['SystemRoot']) / 'System32/drivers/etc/hosts'
    original = path.read_bytes()
    if len(original) > 1024 * 1024:
        raise ValueError('Hosts file exceeds bound')
    addition = ('\r\n# Amplifier owned dependency qualification\r\n'
                + ''.join('127.0.0.1 ' + name + '\r\n::1 ' + name + '\r\n' for name in PACKAGES)).encode('ascii')
    modified = original + addition
    save(output / 'package-domain-guard.json', {'domains': PACKAGES,
         'beforeSha256': hashlib.sha256(original).hexdigest(),
         'duringSha256': hashlib.sha256(modified).hexdigest(),
         'scope': 'Exact hosts-name resolution, not an all-process egress boundary'})
    path.write_bytes(modified)
    try:
        run(['ipconfig.exe', '/flushdns'])
    except BaseException:
        restore_guard((path, original, modified), output)
        raise
    return path, original, modified


def restore_guard(guard, output):
    path, original, modified = guard
    if path.read_bytes() != modified:
        raise ValueError('Hosts file changed concurrently; refusing to overwrite it')
    path.write_bytes(original)
    run(['ipconfig.exe', '/flushdns'])
    save(output / 'package-domain-cleanup.json', {'restored': path.read_bytes() == original,
                                               'sha256': digest(path)})


def verify_inputs(folder, inventory):
    actual = {p.relative_to(folder).as_posix(): digest(p) for p in folder.rglob('*') if p.is_file()}
    if any(p.is_symlink() for p in folder.rglob('*')) or actual != inventory:
        raise ValueError('Dependency delivery bytes differ from their inventory')


def capability_record(output, expected_version):
    """Read the normal updater's framed protocol, never assume bare JSON."""
    from amplifier_web.update_diagnostics import probe_record
    if len(output) > 64 * 1024:
        raise ValueError('Candidate capability output exceeds its bound')
    report = probe_record(output)
    if not report or report.get('ok') is not True or report.get('version') != expected_version:
        raise ValueError('The exact app failed its ordinary candidate capability probe')
    return report


def probe_candidate(python, output, *, version, env):
    """Retain bounded original response even when the probe or parsing fails."""
    command = [str(python), '-B', '-I', '-c',
               'from amplifier_web.app_updates import PROBE;exec(PROBE)']
    try:
        result = subprocess.run(command, env=env, capture_output=True, timeout=120)
        stdout, stderr, code = result.stdout, result.stderr, result.returncode
    except subprocess.TimeoutExpired as error:
        stdout, stderr, code = error.stdout or b'', error.stderr or b'', None
    save(output / 'ordinary-app-capabilities-raw.json', {
        'exitCode': code, 'timedOut': code is None,
        'stdoutBytes': len(stdout), 'stdoutSha256': hashlib.sha256(stdout).hexdigest(),
        'stderrBytes': len(stderr), 'stderrSha256': hashlib.sha256(stderr).hexdigest(),
        'stdout': stdout[:65536].decode('utf-8', errors='replace'),
        'stderr': stderr[:65536].decode('utf-8', errors='replace'),
        'truncated': len(stdout) > 65536 or len(stderr) > 65536})
    if code != 0:
        raise ValueError('The exact app capability process did not succeed')
    return capability_record(stdout, version)


def installed_components(rows, expected):
    found = {}
    for row in rows:
        direct = row.get('direct_url') or {}
        name = direct.get('url', '').removesuffix('.git').rsplit('/', 1)[-1]
        if name in expected:
            found.setdefault(name, set()).add(direct.get('vcs_info', {}).get('commit_id'))
    if any(found.get(name) != {revision} for name, revision in expected.items()):
        raise ValueError('Installed worker source does not match the accepted components')


def build(args):
    if sys.platform != 'win32' or native_target() != 'windows-x86_64' or sys.version_info[:2] != (3, 13):
        raise ValueError('This qualification requires native Windows x64 Python3.13')
    if os.environ.get('GITHUB_ACTIONS') != 'true':
        raise ValueError('Run only in the owned hosted workflow')
    exact(args.source)
    wheel = application_wheel(args.distributions, args.source)
    if str(wheel.version) != args.version:
        raise ValueError('Published version and app wheel differ')
    graph = qualified_host_inputs(args.host_resolution)
    output = args.output.resolve()
    output.mkdir(exist_ok=False)
    env = build_environment()
    uv = shutil.which(args.uv)
    if not uv:
        raise ValueError('The pinned build uv is unavailable')
    collector = output / 'collector-project'
    collector.mkdir()
    runtime = wheel_runtime(wheel.path)
    (collector / 'pyproject.toml').write_text(collector_project(wheel, graph, runtime_manifest=runtime))
    run([uv, '--no-config', '--no-python-downloads', 'lock', '--python', sys.executable,
         '--project', collector], env=env)
    run([uv, '--no-config', '--no-python-downloads', 'sync', '--locked', '--no-dev',
         '--no-install-project', '--python', sys.executable, '--project', collector], env=env)
    python = collector / '.venv/Scripts/python.exe'
    run([python, '-B', '-I', ROOT / 'scripts/collect_consumer_inputs.py', 'collect',
         '--app-wheel', wheel.path, '--source', args.source, '--target', 'windows-x86_64',
         '--profile', 'work', '--output', output / 'collection'], env=env)
    collection_path = output / 'collection/collection.json'
    collection = json.loads(collection_path.read_bytes())
    selected = require_components(collection, collector / 'uv.lock',
                                  context_source=args.context_source, streaming_source=args.streaming_source)
    save(output / 'frozen-sources.json', freeze_sources(collection))
    project, inputs, delivery = output / 'closure', output / 'inputs', output / 'delivery'
    prepare_project(collection=collection_path, seed_lock=collector / 'uv.lock',
                    output=project, bootstrap=['pip==26.3'])
    materialize(project=project, output=inputs, uv=uv, resolve=True)
    delivery.mkdir()
    shutil.copytree(inputs / 'wheelhouse', delivery / 'wheelhouse')
    save(delivery / 'resolver-wheel-receipts.json',
         locked_resolver_wheels(inputs / 'uv.lock', delivery / 'wheelhouse'))
    shutil.copyfile(wheel.path, delivery / wheel.path.name)
    for name in ('materialization.json', 'source-bindings.json', 'runtime-roots.txt', 'wheel-receipts.json', 'uv.lock'):
        shutil.copyfile(inputs / name, delivery / name)
    shutil.copyfile(output / 'frozen-sources.json', delivery / 'frozen-sources.json')
    locked_backend_wheels(uv, inputs, output, wheel.path, env)
    shutil.copyfile(project / 'pyproject.toml', delivery / 'worker-project.toml')
    inventory = {p.relative_to(delivery).as_posix(): digest(p) for p in delivery.rglob('*') if p.is_file()}
    guard = counter = None
    try:
        counter = DeniedConnections()
        guard = package_guard(output)
        fresh = output / 'qualification'
        fresh.mkdir()
        config = fresh / 'uv.toml'
        config.write_text('no-index=true\nfind-links=' + json.dumps([
            str(delivery / 'wheelhouse'), str(delivery / 'build-wheels')]) + '\n')
        direct_env = {k: v for k, v in env.items() if not k.lower().endswith('_proxy')}
        test_env = {**direct_env, 'UV_CONFIG_FILE': str(config), 'UV_NO_INDEX': '1', 'PIP_NO_INDEX': '1',
                    'UV_CACHE_DIR': str(fresh / 'cache'), 'UV_TOOL_DIR': str(fresh / 'tools'),
                    'UV_TOOL_BIN_DIR': str(fresh / 'bin'), 'UV_PYTHON_DOWNLOADS': 'never'}
        probe = '''import socket,json,urllib.request
out={}
for name in %r:
 addresses=sorted({r[4][0] for r in socket.getaddrinfo(name,443)})
 assert addresses and set(addresses)<={'127.0.0.1','::1'},(name,addresses)
 try: urllib.request.build_opener(urllib.request.ProxyHandler({})).open('https://'+name+'/',timeout=3)
 except Exception as e: out[name]={'addresses':addresses,'refused':type(e).__name__}
 else: raise AssertionError('Package domain unexpectedly reachable')
print(json.dumps(out))''' % (PACKAGES,)
        save(output / 'package-domain-probe.json', json.loads(run([sys.executable, '-B', '-I', '-c', probe], env=test_env, capture=True)))
        counter.phase = 'installation'
        # Deliberately match ordinary app_updates resolution flags, with no
        # dependency overrides that could hide an incomplete local package set.
        run([uv, 'tool', 'install', '--force', '--upgrade', '--refresh', '--python', sys.executable,
             delivery / wheel.path.name], env=test_env, cwd=fresh)
        candidate_python = fresh / 'tools/amplifier-unified/Scripts/python.exe'
        # Run this candidate's own normal capability probe, not the producer
        # checkout's app code or the outgoing host's historical probe.
        capability = probe_candidate(candidate_python, output, version=args.version, env=test_env)
        save(output / 'ordinary-app-capabilities.json', capability)
        stamp = json.loads(run([candidate_python, '-B', '-I', '-c',
            'import amplifier_web,json;from pathlib import Path;print((Path(amplifier_web.__file__).parent/"release-source.json").read_text())'],
            env=test_env, capture=True))
        if stamp.get('revision') != args.source:
            raise ValueError('The installed application source changed')
        rows = json.loads(run([candidate_python, '-B', '-I', '-c', PROBE], env=test_env, capture=True))
        run([uv, 'pip', 'check', '--python', candidate_python], env=test_env)
        save(output / 'ordinary-app-installed.json', rows)
        # Re-resolve the canonical exact-source declaration and retained prior
        # lock against the local flat index, as ordinary runtime staging does.
        test_env['UV_CACHE_DIR'] = str(fresh / 'worker-cache')
        test_env['UV_PROJECT_ENVIRONMENT'] = str(fresh / 'worker')
        worker_project = fresh / 'worker-project'
        prepare_worker_project(delivery, worker_project)
        run([uv, 'lock', '--project', worker_project, '--python', sys.executable], env=test_env)
        run([uv, 'sync', '--locked', '--no-dev', '--no-install-project', '--no-editable',
             '--project', worker_project, '--python', sys.executable], env=test_env)
        worker_python = fresh / 'worker/Scripts/python.exe'
        worker_rows = json.loads(run([worker_python, '-B', '-I', '-c', PROBE], env=test_env, capture=True))
        installed_components(worker_rows, selected)
        run([uv, 'pip', 'check', '--python', worker_python], env=test_env)
        save(output / 'worker-installed.json', worker_rows)
        counter.prove_unused()
        save(output / 'package-domain-connections.json', {'counts': counter.counts,
             'proxyEnvironmentCleared': True, 'noPayloadRead': True,
             'scope': 'Connections to the three hosts-mapped package domains during exact app/worker installation'})
        verify_inputs(delivery, inventory)
        save(output / 'qualification.json', {'ok': True, 'source': args.source, 'version': args.version,
             'producerSource': run(['git', 'rev-parse', 'HEAD'], cwd=ROOT, capture=True).strip(),
             'producerFiles': {name: digest(ROOT / 'scripts' / name) for name in (
                 'windows_dependency_delivery.py', 'collect_consumer_inputs.py',
                 'materialize_consumer_inputs.py', 'build_consumer_candidate.py', 'package_consumer_host.py')},
             'hostResolutionSha256': digest(args.host_resolution / 'resolution.json'),
             'target': native_target(), 'python': sys.version,
             'uv': run([uv, '--version'], capture=True).strip(),
             'appWheelSha256': wheel.sha256, 'runtimeDeclarationSha256': hashlib.sha256(runtime.encode()).hexdigest(),
             'selectedComponents': selected, 'ordinaryAppInstall': True, 'lockedWorkerInstall': True,
             'workerBaselineLockSha256': digest(delivery / 'uv.lock'),
             'workerResolvedLockSha256': digest(worker_project / 'uv.lock'),
             'freshCaches': True, 'noIndex': True, 'packageDomainInstallationConnections': 0,
             'paidInference': False, 'serviceStarted': False,
             'limits': 'Exact-domain resolver block and no-index install, not arbitrary all-process egress isolation',
             'files': inventory})
    finally:
        try:
            if counter:
                save(output / 'package-domain-connections-final.json', counter.counts)
            if guard:
                restore_guard(guard, output)
        finally:
            if counter:
                counter.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('distributions', 'host-resolution', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    for name in ('source', 'version', 'context-source', 'streaming-source'):
        parser.add_argument('--' + name, required=True)
    parser.add_argument('--uv', default='uv')
    build(parser.parse_args())


if __name__ == '__main__':
    main()
