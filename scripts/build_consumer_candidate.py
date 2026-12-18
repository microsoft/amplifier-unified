#!/usr/bin/env python3
"""Assemble native host candidates from the ordinary release's exact app inputs.

The input wheel and qualified host graph are produced by the existing release
owner. This build-only coordinator freezes profile sources once, then reuses
the maintained collector, wheel materializer, private-Python builder and archive
sealer. It does not publish, install a service or claim consumer qualification.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(1, str(ROOT))
from collect_consumer_inputs import freeze_sources, git_spec, prepare_project, read_configuration, validate_overrides
from materialize_consumer_inputs import _run_uv_with_retry, build_environment, materialize
from package_consumer_archive import seal
from package_consumer_host import application_source, build, digest, native_target, read_wheel, worker_declaration, selected_reach, python_support
from consumer_native_qualification import qualify


WINDOWS_PRODUCER_SCRIPTS = (
    'install.ps1', 'windows_bootstrap_native.py', 'windows_bootstrap_native.cs',
    'windows_bootstrap_capsule.py', 'windows_private_git.py',
    'windows_consumer_release.py', 'windows_consumer_command.cs', 'scan_windows_consumer.py',
)


def retain_windows_producer_scripts(output):
    """Retain the selected compiler inputs, distinct from application source."""
    source = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    rows, contents = [], {}
    for name in WINDOWS_PRODUCER_SCRIPTS:
        relative = 'scripts/' + name
        raw = subprocess.check_output(['git', '-C', str(ROOT), 'show', source + ':' + relative])
        path = ROOT / relative
        if path.is_symlink() or path.read_bytes().replace(b'\r\n', b'\n') != raw.replace(b'\r\n', b'\n'):
            raise ValueError('Windows compiler input differs from its selected producer source')
        blob = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', source + ':' + relative], text=True).strip()
        contents[name] = raw
        rows.append({'path': relative, 'file': name, 'gitBlob': blob,
                     'bytes': len(raw), 'sha256': hashlib.sha256(raw).hexdigest()})
    destination = Path(output) / 'producer-scripts'
    destination.mkdir()
    for name, raw in contents.items():
        (destination / name).write_bytes(raw)
    receipt = {'schema': 1, 'source': source, 'directory': 'producer-scripts', 'files': rows}
    (Path(output) / 'producer-scripts.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return receipt


def qualified_host_inputs(folder):
    from amplifier_web.app_component_graph import digest as graph_digest, requirements, validate_graph
    folder = Path(folder)
    report = json.loads((folder / 'resolution.json').read_bytes())
    graph = report.get('resolved')
    if (report.get('ok') is not True or validate_graph(graph) != graph
            or graph_digest(graph) != report.get('graphSha256')
            or requirements(graph) != (folder / 'qualified-overrides.txt').read_text()):
        raise ValueError('Host build inputs do not match the ordinary qualified dependency graph')
    return graph


def collector_overrides(lock, graph):
    """Keep worker-only Git sources exact while honoring the qualified host."""
    from amplifier_web.app_component_graph import requirements
    selected = {}
    for package in tomllib.loads(Path(lock).read_text())['package']:
        if 'git' not in package.get('source', {}):
            continue
        spec = git_spec(package['source']['git'])
        row = {'name': package['name'], 'version': package['version'],
               'url': spec['url'], 'revision': spec['revision']}
        if spec['subdirectory']:
            row['subdirectory'] = spec['subdirectory']
        if row['name'] in selected and selected[row['name']] != row:
            raise ValueError('Seed lock has ambiguous native Git selections')
        selected[row['name']] = row
    selected.update({row['name']: row for row in graph})
    return requirements([selected[name] for name in sorted(selected)])


def collector_project(wheel, graph, *, seed_lock=None, runtime_manifest=None):
    """Use the normal worker declaration, retaining its non-registry sources."""
    from amplifier_web.app_component_graph import requirements
    from amplifier_web.runtime_environment import toml_value
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name
    config = tomllib.loads(runtime_manifest if runtime_manifest is not None else
                          (ROOT / 'amplifier_web/runtime_deps/pyproject.toml').read_text())
    config['project']['dependencies'].append('amplifier-unified @ ' + wheel.path.as_uri())
    uv = config['tool']['uv']
    values = {canonicalize_name(Requirement(row).name): row for row in uv.get('override-dependencies', [])}
    qualified = collector_overrides(seed_lock, graph) if seed_lock else requirements(graph)
    for raw in qualified.splitlines():
        requirement = Requirement(raw)
        name = canonicalize_name(requirement.name)
        values[name] = raw
        if requirement.url:
            from collect_consumer_inputs import source_parts
            _base, repository, revision, subdirectory = source_parts(requirement.url)
            uv['sources'][name] = {'git': repository, 'rev': revision}
            if subdirectory:
                uv['sources'][name]['subdirectory'] = subdirectory
    uv['override-dependencies'] = [values[name] for name in sorted(values)]
    return '\n'.join(json.dumps(key) + ' = ' + toml_value(value) for key, value in config.items()) + '\n'


def application_wheel(distributions, source):
    wheels = list(Path(distributions).glob('*.whl'))
    if len(wheels) != 1:
        raise ValueError('Use the one exact application wheel from the ordinary release build')
    wheel = read_wheel(wheels[0].resolve())
    if wheel.name != 'amplifier-unified':
        raise ValueError('Expected the amplifier-unified application wheel')
    application_source(wheel, source)
    return wheel


def common_application(distributions, wheel, source):
    """Bind the original release archive, with no per-platform app rebuild."""
    from amplifier_web.consumer_composition import verify_application
    with zipfile.ZipFile(wheel.path) as archive:
        supports = 'amplifier_web/consumer_composition.py' in archive.namelist()
    path = Path(distributions) / f'amplifier-application-{wheel.version}.zip'
    if not supports and not path.exists() and not path.is_symlink():
        return None  # Explicit historical application, before shared delivery.
    verify_application(wheel.path, path, version=str(wheel.version), revision=source)
    return path


def run(command, *, cwd, env):
    subprocess.run([str(value) for value in command], check=True, cwd=cwd, env=env, stdout=sys.stderr)


def application_manifest(wheel, source, checkout=None):
    """The selected application owns declarations; the producer owns tooling."""
    text = worker_declaration(wheel.path)
    raw = text.encode('utf-8')
    if checkout is not None:
        checkout = Path(checkout).resolve()
        if not re.fullmatch('[a-f0-9]{40}', source):
            raise ValueError('Choose an exact application source')
        actual = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
        if actual != source or subprocess.run(['git', '-C', str(checkout), 'diff', '--quiet', 'HEAD', '--'], check=False).returncode:
            raise ValueError('Application checkout differs from its exact clean source')
        declaration = checkout / 'amplifier_web/runtime_deps/pyproject.toml'
        committed = subprocess.check_output(['git', '-C', str(checkout), 'show',
                                             'HEAD:amplifier_web/runtime_deps/pyproject.toml'])
        if declaration.is_symlink() or not declaration.resolve().is_relative_to(checkout) or committed != raw:
            raise ValueError('Original wheel worker declaration differs from application source')
    return text


def configuration_bytes(path):
    """Capture a bounded feature declaration before any build-side resolution."""
    if path is None:
        return None
    value = read_configuration(path)
    return (json.dumps(value, indent=2) + '\n').encode('utf-8')


def source_override_bytes(path):
    """Capture explicit initial collection choices, never replace frozen proof."""
    if path is None:
        return None
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('Source overrides must be an ordinary JSON file')
    with path.open('rb') as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Source overrides are too large')
    rows = json.loads(raw)
    validate_overrides(rows)
    return (json.dumps(rows, indent=2) + '\n').encode('utf-8')


def verify_frozen_inputs(frozen_sources, runtime_lock, *, wheel, source, worker_manifest, producer, host_graph_sha256,
                         common=None, configuration=None):
    receipt = json.loads((Path(runtime_lock).parent / 'producer-inputs.json').read_bytes())
    expected = {'source': source, 'applicationSource': source, 'producerSource': producer,
                'appWheelSha256': wheel.sha256,
                'hostGraphSha256': host_graph_sha256,
                'workerDeclarationSha256': hashlib.sha256(worker_manifest.encode('utf-8')).hexdigest(),
                'runtimeLockSha256': digest(runtime_lock),
                'collectedFrozenSourcesSha256': digest(frozen_sources),
                'configurationSha256': hashlib.sha256(configuration).hexdigest() if configuration is not None else None}
    if common is not None:
        expected['commonApplication'] = {'name': common.name, 'sha256': digest(common), 'size': common.stat().st_size}
    if any(receipt.get(key) != value for key, value in expected.items()):
        raise ValueError('Frozen producer inputs differ from the selected application and tooling')


def prepare_collection(*, distributions, host_resolution, source, output, frozen_sources=None,
                       runtime_lock=None, uv='uv', application_checkout=None, configuration=None,
                       source_overrides=None):
    if sys.version_info[:2] != (3, 13):
        raise ValueError('Native candidate builders require Python 3.13')
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('Use a new candidate build directory')
    if source_overrides is not None and frozen_sources is not None:
        raise ValueError('Initial source overrides cannot replace frozen source inputs')
    declared = configuration_bytes(configuration)
    overrides = source_override_bytes(source_overrides)
    wheel = application_wheel(distributions, source)
    common = common_application(distributions, wheel, source)
    runtime_manifest = application_manifest(wheel, source, application_checkout)
    producer = subprocess.check_output(['git', '-C', str(ROOT), 'rev-parse', 'HEAD'], text=True).strip()
    graph = qualified_host_inputs(host_resolution)
    graph_sha256 = json.loads((Path(host_resolution) / 'resolution.json').read_bytes())['graphSha256']
    if frozen_sources is not None:
        if runtime_lock is None:
            raise ValueError('Separated application builds require the original frozen runtime lock')
        verify_frozen_inputs(frozen_sources, runtime_lock, wheel=wheel, source=source,
                             worker_manifest=runtime_manifest, producer=producer, host_graph_sha256=graph_sha256,
                             common=common, configuration=declared)
    uv = shutil.which(uv)
    if uv is None:
        raise ValueError('Native candidate preparation requires uv')
    output.mkdir(parents=True)
    if declared is not None:
        (output / 'runtime-configuration.json').write_bytes(declared)
    if overrides is not None:
        (output / 'source-overrides.json').write_bytes(overrides)
    env = build_environment()
    collector = output / 'collector-project'
    collector.mkdir()
    (collector / 'pyproject.toml').write_text(collector_project(
        wheel, graph, seed_lock=runtime_lock, runtime_manifest=runtime_manifest))
    if runtime_lock is not None:
        shutil.copyfile(runtime_lock, collector / 'uv.lock')
    _run_uv_with_retry([uv, '--no-config', '--no-python-downloads', 'lock', '--python', sys.executable,
                        '--project', collector], cwd=output, env=env)
    _run_uv_with_retry([uv, '--no-config', '--no-python-downloads', 'sync', '--locked', '--no-dev',
                        '--no-install-project', '--python', sys.executable, '--project', collector], cwd=output, env=env)
    python = collector / ('.venv/Scripts/python.exe' if os.name == 'nt' else '.venv/bin/python')
    command = [python, '-B', '-I', ROOT / 'scripts/collect_consumer_inputs.py', 'collect',
               '--app-wheel', wheel.path, '--source', source, '--target', native_target(),
               '--output', output / 'collection']
    if declared is not None:
        command.extend(['--configuration', output / 'runtime-configuration.json'])
    else:
        command.extend(['--profile', 'work'])
    if frozen_sources:
        command.extend(['--source-overrides', Path(frozen_sources).resolve(), '--frozen'])
    elif overrides is not None:
        command.extend(['--source-overrides', output / 'source-overrides.json'])
    run(command, cwd=output, env=env)
    receipt = {'schema_version': 1, 'source': source, 'target': native_target(),
               'applicationSource': source,
               'producerSource': producer,
               'appWheelSha256': wheel.sha256,
               'hostGraphSha256': graph_sha256,
               'workerDeclarationSha256': hashlib.sha256(runtime_manifest.encode('utf-8')).hexdigest(),
               'configurationSha256': hashlib.sha256(declared).hexdigest() if declared is not None else None,
               'sourceOverridesSha256': hashlib.sha256(overrides).hexdigest() if overrides is not None else None,
               'runtimeLockSha256': digest(collector / 'uv.lock'),
               'sharedRuntimeLockSha256': digest(Path(runtime_lock)) if runtime_lock else None,
               'frozenSourcesSha256': digest(Path(frozen_sources)) if frozen_sources else None}
    if common is not None:
        receipt['commonApplication'] = {'name': common.name, 'sha256': digest(common), 'size': common.stat().st_size}
    (output / 'producer-inputs.json').write_text(json.dumps(receipt, indent=2) + '\n')
    return wheel, output, python, uv


def candidate(*, distributions, host_resolution, source, output, frozen_sources=None,
              runtime_lock=None, uv='uv', freeze_only=False, mac_signing_identity=None,
              native_prerequisites=None, application_checkout=None, wheel_cache=None, configuration=None,
              reach_archive=None, python_cache=None, sandbox_engine_prefix=None, sandbox_engine_receipt=None,
              source_overrides=None):
    if source_overrides is not None and (not freeze_only or frozen_sources is not None):
        raise ValueError('Source overrides require an initial --freeze-only collection')
    if not freeze_only and (frozen_sources is None or runtime_lock is None):
        raise ValueError('Native payload builds require the shared frozen source receipt')
    wheel, output, collector, uv = prepare_collection(
        distributions=distributions, host_resolution=host_resolution, source=source,
        output=output, frozen_sources=frozen_sources, runtime_lock=runtime_lock, uv=uv,
        application_checkout=application_checkout, configuration=configuration, source_overrides=source_overrides)
    collection = output / 'collection/collection.json'
    if freeze_only:
        frozen = freeze_sources(json.loads(collection.read_bytes()))
        (output / 'frozen-sources.json').write_text(json.dumps(frozen, indent=2) + '\n')
        shutil.copyfile(output / 'collector-project/uv.lock', output / 'runtime-seed.lock')
        receipt_path = output / 'producer-inputs.json'
        receipt = json.loads(receipt_path.read_bytes())
        receipt['collectedFrozenSourcesSha256'] = digest(output / 'frozen-sources.json')
        receipt_path.write_text(json.dumps(receipt, indent=2) + '\n')
        return {'source': source, 'sources': len(frozen), 'frozenSources': str(output / 'frozen-sources.json')}
    project, inputs, host, archive = (output / name for name in ('closure', 'inputs', 'host', 'archive'))
    python_cache = output / 'python-cache' if python_cache is None else Path(python_cache)
    prepare_project(collection=collection, seed_lock=output / 'collector-project/uv.lock',
                    output=project, bootstrap=['pip==26.3'])
    materialize(project=project, output=inputs, uv=uv, wheel_cache=wheel_cache, resolve=True)
    target = native_target()
    reach_archive = acquire_reach(wheel.path, target, output / 'reach-cache', archive=reach_archive)
    common = common_application(distributions, wheel, source)
    composition = {}
    if common is not None:
        output.joinpath('composition').mkdir()
        composition = {'composition_application': common,
                       'runtime_output': output / 'composition' / f'amplifier-runtime-{wheel.version}-{target}.zip',
                       'windows_bootstrap': target.startswith('windows-')}
    if target.startswith('darwin-') and mac_signing_identity is None:
        raise ValueError('macOS payloads require an explicit signing identity; use - for ad-hoc candidate builds')
    manifest = build(app_wheel=wheel.path, wheelhouse=inputs / 'wheelhouse',
                     runtime_requirements=inputs / 'runtime-roots.txt', source_bindings=inputs / 'source-bindings.json',
                     runtime_sources=inputs / 'runtime-sources.json', source=source, target=target,
                     cache=python_cache, output=host, uv=uv, mac_signing_identity=mac_signing_identity,
                     native_prerequisites=native_prerequisites, reach_archive=reach_archive,
                     sandbox_engine_prefix=sandbox_engine_prefix,
                     sandbox_engine_receipt=sandbox_engine_receipt, **composition)
    sealed = seal(host, archive, expected_sha256=digest(host / 'bundle.json'), target=target)
    result = {**sealed, 'schema_version': 1, 'candidate': True, 'published': False,
              'qualification': qualify(host, inputs=inputs),
              'firstChatQualified': False, 'nativeInstallQualified': False,
              'distributions': len(manifest['build_inputs']['wheels']),
              'runtimeSources': len(manifest.get('runtime', {}).get('sources', []))}
    if common is not None:
        from amplifier_web.consumer_composition import _read_runtime_manifest
        runtime = composition['runtime_output']
        _, selected_runtime = _read_runtime_manifest(runtime)
        result['composition'] = {
            'application': {'name': common.name, 'sha256': digest(common), 'size': common.stat().st_size},
            'runtime': {'name': runtime.name, 'sha256': digest(runtime), 'size': runtime.stat().st_size,
                        'inputSha256': selected_runtime['composition']['inputSha256']},
            'completeManifestSha256': sealed['manifestSha256']}
        (output / 'composition/inputs.json').write_text(json.dumps(result['composition'], indent=2) + '\n')
    (output / 'candidate.json').write_text(json.dumps(result, indent=2) + '\n')
    if target.startswith('linux-'):
        from package_consumer_linux import compose
        compose(archive=sealed['archive'], output=output / 'linux-setup',
                archive_sha256=sealed['sha256'], manifest_sha256=sealed['manifestSha256'],
                target=target, cache=python_cache)
    if target == 'windows-x86_64':
        retain_windows_producer_scripts(output)
        command = [collector, '-B', '-I', ROOT / 'scripts/windows_consumer_release.py', 'build-packaged',
                   '--host-archive', sealed['archive'], '--archive-sha256', sealed['sha256'],
                   '--manifest-sha256', sealed['manifestSha256'], '--version', sealed['version'],
                   '--revision', source, '--output', output / 'windows-setup']
        run(command, cwd=output, env=build_environment())
    return result


def acquire_reach(app_wheel, target, cache, *, archive=None):
    """Build-host acquisition only; the end-user payload carries these bytes."""
    if archive is not None:
        return Path(archive)
    selected = selected_reach(app_wheel, target)
    if selected is None:
        return None
    asset = selected['asset']
    # Reuse the already-pinned bounded archive downloader, not another resolver
    # or Reach installation. capture_reach rechecks the local original at use.
    return python_support().download({'filename': asset['sha256'], 'url': asset['url'],
                                      'sha256': asset['sha256'], 'size': asset['bytes']}, Path(cache))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('distributions', 'host-resolution', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--source', required=True)
    parser.add_argument('--application-checkout', type=Path)
    parser.add_argument('--frozen-sources', type=Path)
    parser.add_argument('--runtime-lock', type=Path)
    parser.add_argument('--source-overrides', type=Path,
                        help='Explicit authored selector/commit/reason choices for initial --freeze-only collection')
    parser.add_argument('--configuration', type=Path, help='Explicit credential-free supported feature/source declaration')
    parser.add_argument('--wheel-cache', type=Path, help='Reuse only original wheels matching the newly selected lock hashes')
    parser.add_argument('--python-cache', type=Path, help='Reuse the pinned private Python archive through its existing checksum verifier')
    parser.add_argument('--reach-archive', type=Path, help='Reuse the selected frozen caller original instead of downloading it again')
    parser.add_argument('--sandbox-engine-prefix', type=Path, help='Exact native engine output already built for this target')
    parser.add_argument('--sandbox-engine-receipt', type=Path, help='Original build receipt for that engine prefix')
    parser.add_argument('--freeze-only', action='store_true')
    parser.add_argument('--mac-signing-identity')
    parser.add_argument('--native-prerequisites', type=Path)
    parser.add_argument('--uv', default='uv')
    print(json.dumps(candidate(**vars(parser.parse_args()))))


if __name__ == '__main__':
    main()
