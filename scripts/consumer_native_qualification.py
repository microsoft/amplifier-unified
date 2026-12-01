"""Compare the native installed graph with the complete locked wheel selection.

The ordinary application tests cover a different, smaller environment. This
receipt proves installed package/import checks and the complete native graph;
it does not claim every Work tool's behavior or a real provider chat passed.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import tempfile
import tomllib

from packaging.utils import canonicalize_name

from collect_consumer_inputs import git_spec, sha256

FLAGS = ('ok', 'isolated', 'packageInEnvironment', 'frontendPresent',
         'loginAvailable', 'workerImportsAvailable')


def load(path):
    from amplifier_web.consumer_bundles import _object
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError('Expected bounded original native qualification inputs')
    return json.loads(path.read_bytes(), object_pairs_hook=_object)


def locked_graph(manifest, inputs):
    """Derive expected identities from the resolver lock, not the probe output."""
    from amplifier_web.app_component_graph import validate_graph
    inputs = Path(inputs)
    materialized = load(inputs / 'materialization.json')
    wheels = manifest['build_inputs']['wheels']
    names = [row['name'] for row in wheels]
    if len(set(names)) != len(names) or any(canonicalize_name(name) != name for name in names):
        raise ValueError('Duplicate or noncanonical native wheel selection')
    selected = {row['name']: row for row in wheels}
    app = selected.get('amplifier-unified')
    identity = materialized.get('app', {})
    if (not app or materialized.get('target') != manifest['target']
            or identity.get('revision') != manifest['source']
            or identity.get('version') != manifest['version']
            or identity.get('wheel_sha256') != app['sha256']
            or app['version'] != manifest['version']):
        raise ValueError('Materialized inputs differ from the packaged application')
    lock_path, receipts_path = inputs / 'uv.lock', inputs / 'wheel-receipts.json'
    if (sha256(lock_path) != materialized.get('lock_sha256')
            or sha256(receipts_path) != materialized.get('files', {}).get('wheel-receipts.json')):
        raise ValueError('Native lock or wheel receipts changed after materialization')
    lock = tomllib.loads(lock_path.read_text())
    receipts = load(receipts_path)
    if set(receipts) != set(selected) - {'amplifier-unified'}:
        raise ValueError('Native wheel receipts omit or add selected packages')
    graph = [{'name': 'amplifier-unified', 'version': manifest['version'],
              'url': 'https://github.com/microsoft/amplifier-unified', 'revision': manifest['source']}]
    for name, receipt in receipts.items():
        wheel = selected[name]
        matches = [row for row in lock['package']
                   if canonicalize_name(row['name']) == name and row['version'] == wheel['version']]
        if len(matches) != 1 or receipt.get('sha256') != wheel['sha256']:
            raise ValueError('Native wheel differs from its unique locked input: ' + name)
        package = matches[0]
        row = {'name': name, 'version': wheel['version']}
        acquisition = receipt.get('acquisition', {})
        if 'git' in package['source']:
            origin = git_spec(package['source']['git'])
            if (receipt.get('revision') != origin['revision']
                    or receipt.get('repository') != origin['url']
                    or receipt.get('subdirectory') != origin['subdirectory']
                    or acquisition.get('git') != package['source']['git']):
                raise ValueError('Native Git wheel differs from its locked source: ' + name)
            # The installed runtime's source owner canonicalizes this suffix.
            row.update(url=origin['url'].removesuffix('.git'), revision=origin['revision'])
            if origin['subdirectory']:
                row['subdirectory'] = origin['subdirectory']
        elif set(package['source']) == {'registry'}:
            if receipt.get('revision'):
                raise ValueError('Registry wheel cannot claim a Git source: ' + name)
            if 'sdist' in acquisition:
                original = package.get('sdist', {})
                if (acquisition['sdist'] != original.get('url')
                        or 'sha256:' + acquisition.get('sha256', '') != original.get('hash')
                        or acquisition.get('builtFor') != manifest['target']):
                    raise ValueError('Native source build differs from locked archive: ' + name)
            elif not any(item.get('url') == acquisition.get('url')
                         and item.get('hash') == 'sha256:' + wheel['sha256']
                         and acquisition.get('sha256') == wheel['sha256']
                         for item in package.get('wheels', [])):
                raise ValueError('Registry wheel differs from locked archive: ' + name)
        else:
            raise ValueError('Native graph contains an unrecorded local input: ' + name)
        graph.append(row)
    return validate_graph(sorted(graph, key=lambda row: row['name']))


def verify(record, *, manifest, manifest_sha256, inputs):
    from amplifier_web.app_component_graph import digest, validate_graph
    if (not isinstance(record, dict) or record.get('schema_version') != 1
            or record.get('manifestSha256') != manifest_sha256
            or record.get('materializationSha256') != sha256(Path(inputs) / 'materialization.json')):
        raise ValueError('Native qualification belongs to other packaged inputs')
    qualified = record['runtime']
    graph = validate_graph(qualified['componentGraph'])
    probe = qualified['probe']
    if (any(probe.get(flag) is not True for flag in FLAGS)
            or probe.get('version') != manifest['version'] or probe.get('stage') != 'complete'
            or qualified.get('extras') != manifest.get('features', [])
            or qualified.get('componentDigest') != digest(graph)
            or graph != locked_graph(manifest, inputs)):
        raise ValueError('Actual installed native graph or probe differs from the complete locked inputs')
    return graph


def qualify(host, *, inputs):
    from amplifier_web.consumer_bundles import validate_bundle
    from materialize_consumer_inputs import build_environment
    host, inputs = Path(host).resolve(), Path(inputs).resolve()
    manifest_sha256 = sha256(host / 'bundle.json')
    manifest = validate_bundle(host, expected_sha256=manifest_sha256)
    # No credential, service, component selection or data directory of the
    # build machine enters this one-purpose package probe.
    with tempfile.TemporaryDirectory(prefix='.consumer-qualification-', dir=host.parent) as work:
        env = build_environment()
        for name in ('OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'AZURE_OPENAI_API_KEY',
                     'GOOGLE_API_KEY', 'GEMINI_API_KEY', 'GITHUB_TOKEN', 'COPILOT_GITHUB_TOKEN'):
            env.pop(name, None)
        env.update(AMPLIFIER_WEB_HOME=str(Path(work) / 'app'), AMPLIFIER_HOME=str(Path(work) / 'shared'),
                   AMPLIFIER_SESSION_STATE_HOME=str(Path(work) / 'sessions'),
                   AMPLIFIER_TERMINAL_HOME=str(Path(work) / 'terminals'))
        probe = '''import asyncio,json,sys
from pathlib import Path
from amplifier_web.consumer_runtime import load_runtime
from amplifier_web.consumer_updates import qualify_runtime
runtime=load_runtime(Path(sys.argv[1]),expected_sha256=sys.argv[2])
assert Path(sys.prefix).resolve()==runtime.folder/'python'
print(json.dumps(asyncio.run(qualify_runtime(runtime))))
'''
        result = subprocess.run([str(host / manifest['python']), '-B', '-I', '-c', probe,
                                 str(host), manifest_sha256], cwd=work, env=env,
                                capture_output=True, text=True, check=True, timeout=180,
                                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    record = {'schema_version': 1, 'manifestSha256': manifest_sha256,
              'materializationSha256': sha256(inputs / 'materialization.json'),
              'runtime': json.loads(result.stdout)}
    verify(record, manifest=manifest, manifest_sha256=manifest_sha256, inputs=inputs)
    validate_bundle(host, expected_sha256=manifest_sha256)
    return record
