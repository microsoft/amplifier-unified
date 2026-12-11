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


def load(path, *, limit=4 * 1024 * 1024):
    from amplifier_web.consumer_bundles import _object
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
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
            or graph != (reused_graph(manifest, inputs, record['runtimeReuse'])
                         if 'runtimeReuse' in record else locked_graph(manifest, inputs))):
        raise ValueError('Actual installed native graph or probe differs from the complete locked inputs')
    return graph


def reused_graph(manifest, inputs, reuse):
    """Keep original materialization immutable when only app/signatures change."""
    from amplifier_web.consumer_composition import composed_manifest, runtime_descriptor
    from amplifier_web.consumer_bundles import MAX_MANIFEST_BYTES
    inputs = Path(inputs)
    originals = {}
    for name in ('manifest', 'candidate', 'runtime'):
        path = inputs / ('original-' + name + '.json')
        if reuse.get(name + 'Sha256') != sha256(path):
            raise ValueError('Retained runtime qualification input changed')
        originals[name] = load(path, limit=MAX_MANIFEST_BYTES if name != 'candidate' else 4 * 1024 * 1024)
    original, candidate = originals['manifest'], originals['candidate']
    runtime = runtime_descriptor(originals['runtime'])
    application_path = inputs / 'application.json'
    if reuse.get('applicationSha256') != sha256(application_path):
        raise ValueError('Composed application descriptor changed')
    application = load(application_path, limit=MAX_MANIFEST_BYTES)
    expected = composed_manifest(application, runtime)
    if any(expected[key] != manifest[key] for key in ('source', 'version', 'target')):
        raise ValueError('Composed application differs from the final native identity')
    if ('runtimeReuse' in candidate.get('qualification', {})
            or candidate.get('manifestSha256') != reuse['manifestSha256']
            or any(candidate.get(key) != original.get(key) for key in ('source', 'version', 'target'))
            or any(runtime.get(key) != original.get(key) for key in ('source', 'version', 'target'))
            or candidate.get('composition', {}).get('runtime') != reuse.get('archive')
            or runtime['composition']['inputSha256'] != reuse['archive'].get('inputSha256')
            or runtime['composition']['applicationVersion'] not in {None, manifest['version']}):
        raise ValueError('Retained runtime differs from its original qualified candidate')
    graph = verify(candidate['qualification'], manifest=original,
                   manifest_sha256=reuse['manifestSha256'], inputs=inputs)
    original_inputs = dict(original['build_inputs'])
    original_inputs['wheels'] = [row for row in original_inputs['wheels'] if row['name'] != 'amplifier-unified']
    original_files = {row['path']: row for row in original.get('files', [])}
    if (runtime['build_inputs'] != original_inputs
            or any(row != original_files.get(row['path']) for row in runtime['files'])
            or any(runtime.get(key) != original.get(key)
                   for key in ('python', 'features', 'runtime_roots', 'runtime'))):
        raise ValueError('Reusable runtime no longer matches the original materialized payload')
    # Application identity is deliberately new. No dependency or build receipt
    # is rewritten to pretend it was materialized with that application.
    for key in ('target', 'python', 'features', 'runtime_roots', 'runtime'):
        if manifest.get(key) != runtime.get(key):
            raise ValueError('Composition changed the retained runtime selection')
    before = {key: value for key, value in runtime['build_inputs'].items() if key != 'signing'}
    after = {key: value for key, value in manifest['build_inputs'].items() if key != 'signing'}
    app = [row for row in after['wheels'] if row['name'] == 'amplifier-unified']
    after['wheels'] = [row for row in after['wheels'] if row['name'] != 'amplifier-unified']
    if (before != after or len(app) != 1 or app[0]['version'] != manifest['version']
            or app[0]['sha256'] != application['wheel']['sha256']
            or any(row['name'] == 'amplifier-unified' for row in before['wheels'])):
        raise ValueError('Composition changed the retained dependency graph')
    signing = manifest['build_inputs'].get('signing', {})
    if (signing.get('kind') != 'macos-codesign' or signing.get('adHoc') is not False
            or not str(signing.get('identity', '')).startswith('Developer ID Application:')):
        raise ValueError('Retained runtime requires the normal Developer ID transformation')
    old = {row['path']: row for row in runtime['files']}
    new = {row['path']: row for row in manifest['files']}
    wanted = {row['path']: row for row in expected['files']}
    if new.keys() != wanted.keys() or any(new[path] != wanted[path] for path in new.keys() - old.keys()):
        raise ValueError('Signing added files or changed the original composed application')
    signed = {row['path']: row for row in signing.get('files', [])}
    records = {'python/lib/python3.13/site-packages/' + name
               for name in signing.get('updatedWheelRecords', [])}
    if (not signed or len(signed) != len(signing['files']) or not signed.keys() <= old.keys()
            or not records <= old.keys() or any(not name.endswith('.dist-info/RECORD') for name in records)):
        raise ValueError('Signing transformation does not name retained runtime files')
    for path, previous in old.items():
        current = new.get(path)
        if current is None or current['mode'] != previous['mode']:
            raise ValueError('Signing removed or changed a retained runtime file mode')
        if path in signed:
            change = signed[path]
            if (change.get('beforeSha256') != previous['sha256']
                    or change.get('sha256') != current['sha256']):
                raise ValueError('Signing transformation lost its original file binding')
        elif path not in records and current != previous:
            raise ValueError('Signing changed an unrelated retained runtime file')
    return [{**row, 'version': manifest['version'], 'revision': manifest['source']}
            if row['name'] == 'amplifier-unified' else row for row in graph]


def qualify(host, *, inputs, runtime_reuse=None):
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
    if runtime_reuse is not None:
        record['runtimeReuse'] = runtime_reuse
    verify(record, manifest=manifest, manifest_sha256=manifest_sha256, inputs=inputs)
    validate_bundle(host, expected_sha256=manifest_sha256)
    return record
