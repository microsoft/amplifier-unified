"""The complete native graph is independently bound to locked build inputs."""
import json
import copy
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import consumer_native_qualification as native
from amplifier_web.app_component_graph import digest


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))


def input_fixture(folder, manifest, *, work=False):
    """Synthetic materialization, separate from the synthetic probe result."""
    inputs = folder / 'inputs'; inputs.mkdir(parents=True)
    source = 'https://github.com/example/work?rev=main&subdirectory=modules/tool#' + 'b' * 40
    receipts = {}
    lock = 'package = []\n'
    graph = [{'name': 'amplifier-unified', 'version': manifest['version'],
              'url': 'https://github.com/microsoft/amplifier-unified', 'revision': manifest['source']}]
    if work:
        wheel = {'name': 'work-only-tool', 'version': '1.0', 'sha256': 'c' * 64}
        manifest['build_inputs']['wheels'].append(wheel)
        receipts[wheel['name']] = {'sha256': wheel['sha256'], 'revision': 'b' * 40,
            'repository': 'https://github.com/example/work', 'subdirectory': 'modules/tool',
            'acquisition': {'git': source}}
        lock = '[[package]]\nname="work-only-tool"\nversion="1.0"\nsource={git=' + json.dumps(source) + '}\n'
        graph.append({'name': wheel['name'], 'version': wheel['version'], 'url': 'https://github.com/example/work',
                      'revision': 'b' * 40, 'subdirectory': 'modules/tool'})
    (inputs / 'uv.lock').write_text(lock)
    write(inputs / 'wheel-receipts.json', receipts)
    app = manifest['build_inputs']['wheels'][0]
    write(inputs / 'materialization.json', {'target': manifest['target'],
        'app': {'revision': manifest['source'], 'version': manifest['version'], 'wheel_sha256': app['sha256']},
        'lock_sha256': native.sha256(inputs / 'uv.lock'),
        'files': {'wheel-receipts.json': native.sha256(inputs / 'wheel-receipts.json')}})
    sidecar = folder / 'archive' / f'amplifier-unified-{manifest["version"]}-{manifest["target"]}.manifest.json'
    write(sidecar, manifest)
    qualified = {'schema_version': 1, 'manifestSha256': native.sha256(sidecar),
        'materializationSha256': native.sha256(inputs / 'materialization.json'),
        'runtime': {'probe': {**{flag: True for flag in native.FLAGS},
                              'version': manifest['version'], 'stage': 'complete'},
                    'componentGraph': graph, 'componentDigest': digest(graph), 'extras': []}}
    return inputs, qualified


def application_qualification(root, evidence, source, version, monkeypatch):
    import release_qualification as qualification
    monkeypatch.setattr(qualification, 'identity', lambda path: {'revision': source, 'version': version})
    expected = qualification.candidate(root, evidence)
    receipts = root / 'qualification'; receipts.mkdir()
    runtime = {'graph': []}
    write(receipts / 'qualified-runtime.json', runtime)
    write(receipts / 'runtime.json', {'candidate': expected, 'runtime': qualification.digest(runtime)})
    return {'evidence': evidence, 'candidate': expected, 'receipts': receipts}


@pytest.fixture
def selected(tmp_path):
    manifest = {'source': 'a' * 40, 'version': '1.2.3', 'target': 'linux-aarch64',
                'build_inputs': {'wheels': [{'name': 'amplifier-unified', 'version': '1.2.3', 'sha256': 'd' * 64}]}}
    inputs, record = input_fixture(tmp_path, manifest, work=True)
    return manifest, inputs, record


def verify(selected):
    manifest, inputs, record = selected
    return native.verify(record, manifest=manifest, manifest_sha256=record['manifestSha256'], inputs=inputs)


def test_work_only_component_is_checked_against_independent_locked_source(selected):
    graph = verify(selected)
    assert graph[1]['name'] == 'work-only-tool' and graph[1]['revision'] == 'b' * 40


def reused_fixture(folder):
    from amplifier_web.consumer_composition import runtime_input_digest
    original = {'source': 'a' * 40, 'version': '1.2.3', 'target': 'darwin-aarch64',
        'python': 'python/bin/python3.13', 'features': [], 'runtime_roots': [],
        'build_inputs': {'wheels': [{'name': 'amplifier-unified', 'version': '1.2.3', 'sha256': 'd' * 64}],
                         'signing': {'kind': 'macos-codesign', 'adHoc': True, 'identity': '-'}},
        'files': [{'path': path, 'sha256': '1' * 64, 'size': 10, 'mode': mode} for path, mode in
                  [('python/bin/python3.13', 0o755), ('runtime/source.py', 0o644),
                   ('python/lib/python3.13/site-packages/work.dist-info/RECORD', 0o644)]]}
    inputs, old_probe = input_fixture(folder, original, work=True)
    runtime = copy.deepcopy(original)
    runtime['build_inputs']['wheels'] = runtime['build_inputs']['wheels'][1:]
    contract = {'requiresPython': '>=3.13', 'requiresDist': [], 'providesExtra': [], 'workerSha256': '5' * 64}
    runtime['composition'] = {'schemaVersion': 1, 'kind': 'amplifier-runtime', 'applicationContract': contract,
                              'applicationVersion': None, 'inputSha256': runtime_input_digest(runtime, contract)}
    archive = {'name': 'amplifier-runtime-1.2.3-darwin-aarch64.zip', 'sha256': '6' * 64, 'size': 123,
               'inputSha256': runtime['composition']['inputSha256']}
    write(inputs / 'original-manifest.json', original)
    candidate = {key: original[key] for key in ('source', 'version', 'target')}
    candidate.update(manifestSha256=native.sha256(inputs / 'original-manifest.json'),
                     qualification=old_probe, composition={'runtime': archive})
    write(inputs / 'original-candidate.json', candidate)
    write(inputs / 'original-runtime.json', runtime)
    reuse = {name + 'Sha256': native.sha256(inputs / ('original-' + name + '.json'))
             for name in ('manifest', 'candidate', 'runtime')}
    reuse['archive'] = archive
    final = copy.deepcopy(original)
    final.update(version='1.2.4', source='f' * 40)
    final['build_inputs']['wheels'][0].update(version='1.2.4', sha256='8' * 64)
    application = {'schemaVersion': 1, 'kind': 'amplifier-application', 'version': final['version'],
        'revision': final['source'], 'contract': contract,
        'wheel': {'filename': 'amplifier_unified-1.2.4-py3-none-any.whl', 'sha256': '8' * 64,
                  'size': 100, 'origin': 'file:///original/app.whl'},
        'files': [{'path': 'amplifier_web/cli.py', 'sha256': '4' * 64, 'size': 10, 'mode': 0o644}]}
    write(inputs / 'application.json', application)
    reuse['applicationSha256'] = native.sha256(inputs / 'application.json')
    final['files'].append({**application['files'][0], 'path': 'python/lib/python3.13/site-packages/amplifier_web/cli.py'})
    final['files'][0].update(sha256='2' * 64, size=12)
    final['files'][2].update(sha256='3' * 64, size=14)
    final['build_inputs']['signing'] = {'kind': 'macos-codesign', 'adHoc': False,
        'identity': 'Developer ID Application: Test',
        'files': [{'path': final['python'], 'beforeSha256': '1' * 64, 'sha256': '2' * 64}],
        'updatedWheelRecords': ['work.dist-info/RECORD']}
    record = copy.deepcopy(old_probe)
    record['runtimeReuse'] = reuse
    record['runtime']['probe']['version'] = final['version']
    record['runtime']['componentGraph'][0].update(version=final['version'], revision=final['source'])
    record['runtime']['componentDigest'] = digest(record['runtime']['componentGraph'])
    return final, inputs, record


def test_retained_runtime_changes_app_and_signatures_without_rewriting_materialization(tmp_path):
    selected = reused_fixture(tmp_path)
    before = {path.name: path.read_bytes() for path in selected[1].iterdir()}
    graph = verify(selected)
    assert graph[0]['revision'] == 'f' * 40 and graph[1]['revision'] == 'b' * 40
    assert native.load(selected[1] / 'materialization.json')['app']['revision'] == 'a' * 40
    assert before == {path.name: path.read_bytes() for path in selected[1].iterdir()}


@pytest.mark.parametrize('change', ['manifest', 'candidate', 'runtime', 'dependency', 'original-signature',
    'final-signature', 'unrelated-file', 'missing-file', 'extra-file', 'application-file', 'file-mode',
    'extra-signature', 'arbitrary-record', 'ad-hoc'])
def test_retained_runtime_rejects_substitution_or_unexplained_transformation(tmp_path, change):
    manifest, inputs, record = selected = reused_fixture(tmp_path)
    if change in {'manifest', 'candidate', 'runtime'}:
        (inputs / ('original-' + change + '.json')).write_text('{}')
    elif change == 'dependency':
        manifest['build_inputs']['wheels'][1]['sha256'] = '0' * 64
    elif change in {'original-signature', 'final-signature'}:
        manifest['build_inputs']['signing']['files'][0][
            'beforeSha256' if change == 'original-signature' else 'sha256'] = '0' * 64
    elif change == 'unrelated-file':
        manifest['files'][1]['sha256'] = '0' * 64
    elif change == 'missing-file':
        manifest['files'].pop(1)
    elif change == 'extra-file':
        manifest['files'].append({**manifest['files'][1], 'path': 'runtime/unselected.py'})
    elif change == 'application-file':
        manifest['files'][-1]['sha256'] = '0' * 64
    elif change == 'file-mode':
        manifest['files'][0]['mode'] = 0o644
    elif change == 'extra-signature':
        manifest['build_inputs']['signing']['files'].append({'path': 'not-retained'})
    elif change == 'arbitrary-record':
        manifest['build_inputs']['signing']['updatedWheelRecords'].append('../../runtime/source.py')
    else:
        manifest['build_inputs']['signing']['adHoc'] = True
    with pytest.raises(ValueError):
        verify(selected)


@pytest.mark.parametrize('change', ['missing-row', 'extra-row', 'commit', 'version', 'hash', 'subdirectory',
                                  'lock', 'wheel-receipts', 'probe', 'manifest', 'materialization'])
def test_changed_graph_or_inputs_never_qualify(selected, change):
    manifest, inputs, record = selected
    graph = record['runtime']['componentGraph']
    if change == 'missing-row':
        graph.pop()
    elif change == 'extra-row':
        graph.append({'name': 'z-unselected', 'version': '1'})
    elif change in ('commit', 'version', 'subdirectory'):
        graph[1][{'commit': 'revision'}.get(change, change)] = 'e' * 40 if change == 'commit' else 'changed'
    elif change == 'hash':
        manifest['build_inputs']['wheels'][1]['sha256'] = 'e' * 64
    elif change in ('lock', 'wheel-receipts'):
        (inputs / ('uv.lock' if change == 'lock' else 'wheel-receipts.json')).write_text('changed')
    elif change == 'probe':
        record['runtime']['probe']['workerImportsAvailable'] = False
    elif change == 'manifest':
        manifest['source'] = 'e' * 40
    else:
        record['materializationSha256'] = 'e' * 64
    # A self-consistent probe digest still cannot replace the locked selection.
    record['runtime']['componentDigest'] = digest(graph)
    with pytest.raises(ValueError):
        verify(selected)


def test_registry_artifact_must_match_lock_even_when_graph_version_matches(selected):
    manifest, inputs, record = selected
    name = 'work-only-tool'
    row = record['runtime']['componentGraph'][1]
    for key in ('url', 'revision', 'subdirectory'):
        row.pop(key)
    wheel = manifest['build_inputs']['wheels'][1]
    url = 'https://example.invalid/worker.whl'
    lock = '[[package]]\nname="work-only-tool"\nversion="1.0"\nsource={registry="https://example.invalid"}\nwheels=[{url=' + json.dumps(url) + ',hash="sha256:' + wheel['sha256'] + '"}]\n'
    (inputs / 'uv.lock').write_text(lock)
    receipts = {name: {'sha256': wheel['sha256'], 'acquisition': {'url': url, 'sha256': wheel['sha256']}}}
    write(inputs / 'wheel-receipts.json', receipts)
    materialized = native.load(inputs / 'materialization.json')
    materialized['lock_sha256'] = native.sha256(inputs / 'uv.lock')
    materialized['files']['wheel-receipts.json'] = native.sha256(inputs / 'wheel-receipts.json')
    write(inputs / 'materialization.json', materialized)
    record['materializationSha256'] = native.sha256(inputs / 'materialization.json')
    record['runtime']['componentDigest'] = digest(record['runtime']['componentGraph'])
    verify(selected)
    receipts[name]['acquisition']['url'] += '-different'
    write(inputs / 'wheel-receipts.json', receipts)
    materialized['files']['wheel-receipts.json'] = native.sha256(inputs / 'wheel-receipts.json')
    write(inputs / 'materialization.json', materialized)
    record['materializationSha256'] = native.sha256(inputs / 'materialization.json')
    with pytest.raises(ValueError, match='Registry wheel differs'):
        verify(selected)


def test_probe_runs_only_packaged_python_with_owned_homes_and_no_live_selection(selected, tmp_path, monkeypatch):
    from types import SimpleNamespace
    import amplifier_web.consumer_bundles as bundles
    manifest, inputs, record = selected
    host = tmp_path / 'payload'; host.mkdir()
    manifest['python'] = 'python/bin/python3.13'
    write(host / 'bundle.json', manifest)
    record['manifestSha256'] = native.sha256(host / 'bundle.json')
    monkeypatch.setattr(bundles, 'validate_bundle', lambda *a, **kw: manifest)
    monkeypatch.setenv('AMPLIFIER_HOME', '/original-live-home')
    monkeypatch.setenv('AMPLIFIER_SOURCE_STORE', '/original-live-store')
    monkeypatch.setenv('OPENAI_API_KEY', 'never-in-the-probe')
    def run(command, **kwargs):
        assert command[0] == str(host / manifest['python'])
        assert command[1:4] == ['-B', '-I', '-c']
        assert kwargs['env']['AMPLIFIER_HOME'].startswith(str(tmp_path))
        assert kwargs['env']['AMPLIFIER_WEB_HOME'].startswith(str(tmp_path))
        assert 'AMPLIFIER_SOURCE_STORE' not in kwargs['env']
        assert 'OPENAI_API_KEY' not in kwargs['env']
        return SimpleNamespace(stdout=json.dumps(record['runtime']))
    monkeypatch.setattr(native.subprocess, 'run', run)
    assert native.qualify(host, inputs=inputs)['runtime'] == record['runtime']
    assert not list(tmp_path.glob('.consumer-qualification-*'))


@pytest.mark.parametrize('runtime_kind', ['absent', 'editable', 'same', 'changed'])
def test_native_graph_keeps_ordinary_scope_and_refuses_shared_commit_changes(selected, tmp_path, monkeypatch, runtime_kind):
    import release_qualification as qualification
    from amplifier_web.app_component_graph import requirements
    manifest, _, record = selected
    graph = verify(selected)
    evidence = tmp_path / 'ordinary'; evidence.mkdir()
    write(evidence / 'resolution.json', {'ok': True, 'resolved': [graph[1]]})
    (evidence / 'qualified-overrides.txt').write_text(requirements([graph[1]]))
    (evidence / 'development.lock').write_text('ordinary host selection')
    selected_app = application_qualification(tmp_path, evidence, manifest['source'], manifest['version'], monkeypatch)
    if runtime_kind != 'absent':
        direct = {'url': 'file:///owned-checkout', 'dir_info': {'editable': True}}
        if runtime_kind != 'editable':
            direct = {'url': graph[1]['url'], 'subdirectory': graph[1]['subdirectory'],
                      'vcs_info': {'vcs': 'git', 'commit_id': ('e' if runtime_kind == 'changed' else 'b') * 40}}
        runtime = {'graph': [{'name': graph[1]['name'], 'version': '1.0', 'direct': direct}]}
        write(selected_app['receipts'] / 'qualified-runtime.json', runtime)
        write(selected_app['receipts'] / 'runtime.json', {'candidate': selected_app['candidate'], 'runtime': qualification.digest(runtime)})
    if runtime_kind == 'changed':
        with pytest.raises(ValueError, match='stops before it publishes'):
            qualification.verify_native_consumer(tmp_path, evidence, selected_app['candidate'], graph, selected_app['receipts'])
        return
    scope = qualification.verify_native_consumer(tmp_path, evidence, selected_app['candidate'], graph, selected_app['receipts'])
    assert scope['hostCompared'] == ['work-only-tool']
    assert scope[{'absent': 'runtimeAbsent', 'editable': 'runtimeEditable', 'same': 'runtimeCompared'}[runtime_kind]] == ['work-only-tool']
    if runtime_kind != 'same':
        assert scope['runtimeCompared'] == []
