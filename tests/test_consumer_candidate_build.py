import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tomllib
import os
import subprocess
import sys
import zipfile
import hashlib

import pytest

SPEC = importlib.util.spec_from_file_location('consumer_candidate', Path(__file__).parents[1] / 'scripts/build_consumer_candidate.py')
candidate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(candidate)


@pytest.mark.parametrize('change', ['none', 'crlf', 'modified'])
def test_retained_windows_compiler_inputs_bind_exact_git_source(tmp_path, monkeypatch, change):
    root = tmp_path / 'producer'
    (root / 'scripts').mkdir(parents=True)
    for name in candidate.WINDOWS_PRODUCER_SCRIPTS:
        (root / 'scripts' / name).write_bytes((name + '\noriginal\n').encode())
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c',
                    'user.email=test@example.invalid', 'commit', '-qm', 'Compiler inputs'], check=True)
    source = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    selected = root / 'scripts' / candidate.WINDOWS_PRODUCER_SCRIPTS[0]
    original = selected.read_bytes()
    if change == 'crlf':
        selected.write_bytes(original.replace(b'\n', b'\r\n'))
    elif change == 'modified':
        selected.write_bytes(original + b'changed')
    monkeypatch.setattr(candidate, 'ROOT', root)
    output = tmp_path / 'output'
    output.mkdir()
    if change == 'modified':
        with pytest.raises(ValueError, match='selected producer'):
            candidate.retain_windows_producer_scripts(output)
        assert not (output / 'producer-scripts').exists()
        return
    receipt = candidate.retain_windows_producer_scripts(output)
    assert receipt['source'] == source
    for row in receipt['files']:
        raw = subprocess.check_output(['git', '-C', str(root), 'show', source + ':' + row['path']])
        assert (output / 'producer-scripts' / row['file']).read_bytes() == raw
        assert row['sha256'] == hashlib.sha256(raw).hexdigest()
        assert row['bytes'] == len(raw)
    with pytest.raises(FileExistsError):
        candidate.retain_windows_producer_scripts(output)


def host_receipt(tmp_path):
    from amplifier_web.app_component_graph import digest, requirements
    graph = [{'name': 'example-host', 'version': '1.0', 'url': 'https://github.com/microsoft/example', 'revision': 'a' * 40}]
    (tmp_path / 'resolution.json').write_text(json.dumps({'ok': True, 'resolved': graph, 'graphSha256': digest(graph)}))
    (tmp_path / 'qualified-overrides.txt').write_text(requirements(graph))
    return graph


def test_host_receipt_does_not_accept_changed_overrides_or_resolution(tmp_path):
    graph = host_receipt(tmp_path)
    assert candidate.qualified_host_inputs(tmp_path) == graph
    (tmp_path / 'qualified-overrides.txt').write_text('example-host>=1\n')
    with pytest.raises(ValueError, match='qualified dependency'):
        candidate.qualified_host_inputs(tmp_path)
    host_receipt(tmp_path)
    report = json.loads((tmp_path / 'resolution.json').read_text())
    report['resolved'][0]['revision'] = 'b' * 40
    (tmp_path / 'resolution.json').write_text(json.dumps(report))
    with pytest.raises(ValueError, match='qualified dependency'):
        candidate.qualified_host_inputs(tmp_path)


def test_collector_preserves_qualified_host_and_pins_worker_only_source(tmp_path):
    graph = host_receipt(tmp_path)
    lock = tmp_path / 'uv.lock'
    lock.write_text('''[[package]]
name = "example-host"
version = "1.0"
source = { git = "https://github.com/microsoft/example?rev=main#''' + 'b' * 40 + '''" }
[[package]]
name = "example-worker"
version = "2.0"
source = { git = "https://github.com/microsoft/worker?rev=main&subdirectory=module#''' + 'c' * 40 + '''" }
''')
    result = candidate.collector_overrides(lock, graph)
    assert 'example@' + 'a' * 40 in result
    assert 'example@' + 'b' * 40 not in result
    assert 'worker@' + 'c' * 40 + '#subdirectory=module' in result


def test_native_candidate_refuses_unfrozen_source_resolution(tmp_path):
    with pytest.raises(ValueError, match='frozen source'):
        candidate.candidate(distributions=tmp_path, host_resolution=tmp_path, source='a' * 40, output=tmp_path / 'new')


@pytest.mark.parametrize('retained_python', [False, True])
@pytest.mark.parametrize('target', ['linux-aarch64', 'darwin-aarch64', 'windows-aarch64'])
def test_native_candidate_passes_original_caches_to_hash_verifying_owners(tmp_path, monkeypatch, retained_python, target):
    import package_consumer_linux
    wheel_cache = tmp_path / 'original-delivery'
    python_cache = tmp_path / ('retained-python' if retained_python else 'python-cache')
    wheel = SimpleNamespace(path=tmp_path / 'original.whl')
    monkeypatch.setattr(candidate, 'prepare_collection', lambda **kw: (wheel, tmp_path, None, 'uv'))
    monkeypatch.setattr(candidate, 'prepare_project', lambda **kw: None)
    observed = {}
    def materialize(**kw):
        observed['materialize'] = kw
    def build(**kw):
        observed['build'] = kw
        return {'build_inputs': {'wheels': []}}
    def compose(**kw):
        observed['compose'] = kw
    monkeypatch.setattr(candidate, 'materialize', materialize)
    monkeypatch.setattr(candidate, 'build', build)
    monkeypatch.setattr(candidate, 'native_target', lambda: target)
    monkeypatch.setattr(candidate, 'acquire_reach', lambda *a, **kw: None)
    monkeypatch.setattr(candidate, 'common_application', lambda *a: None)
    monkeypatch.setattr(candidate, 'digest', lambda *a: 'b' * 64)
    monkeypatch.setattr(candidate, 'seal', lambda *a, **kw: {
        'archive': str(tmp_path / 'host.zip'), 'sha256': 'c' * 64, 'manifestSha256': 'b' * 64})
    monkeypatch.setattr(candidate, 'qualify', lambda *a, **kw: {'ok': True})
    monkeypatch.setattr(package_consumer_linux, 'compose', compose)
    args = ['candidate', '--distributions', str(tmp_path), '--host-resolution', str(tmp_path),
            '--source', 'a' * 40, '--output', str(tmp_path), '--frozen-sources', str(tmp_path / 'frozen'),
            '--runtime-lock', str(tmp_path / 'lock'), '--wheel-cache', str(wheel_cache)]
    if retained_python:
        args += ['--python-cache', str(python_cache)]
    if target.startswith('darwin-'):
        args += ['--mac-signing-identity=-']
    prefix, receipt = None, None
    if not target.startswith('windows-'):
        prefix, receipt = tmp_path / 'engines/runtime/sandbox', tmp_path / 'engine-build.json'
        args += ['--sandbox-engine-prefix', str(prefix), '--sandbox-engine-receipt', str(receipt)]
    monkeypatch.setattr(sys, 'argv', args)
    candidate.main()
    assert observed['materialize']['wheel_cache'] == wheel_cache
    assert observed['materialize']['resolve'] is True
    assert observed['build']['cache'] == python_cache
    assert observed['build']['sandbox_engine_prefix'] == prefix
    assert observed['build']['sandbox_engine_receipt'] == receipt
    assert 'sandbox_engine_prefix' not in observed['materialize']
    if target.startswith('linux-'):
        assert observed['compose']['cache'] == python_cache
    else:
        assert 'compose' not in observed


def test_native_reach_acquisition_uses_original_app_selection_and_existing_bounded_downloader(tmp_path, monkeypatch):
    row = {'url': 'https://github.com/example/tool/releases/download/v1/caller.tar.gz',
           'sha256': 'a' * 64, 'bytes': 123}
    observed = []
    def selected(wheel, target):
        assert wheel == tmp_path / 'original.whl' and target == 'linux-aarch64'
        return {'asset': row}
    def download(asset, cache):
        observed.append((asset, cache))
        return cache / asset['filename']
    monkeypatch.setattr(candidate, 'selected_reach', selected)
    monkeypatch.setattr(candidate, 'python_support', lambda: SimpleNamespace(download=download))
    result = candidate.acquire_reach(tmp_path / 'original.whl', 'linux-aarch64', tmp_path / 'cache')
    assert result == tmp_path / 'cache' / ('a' * 64)
    assert observed == [({'url': row['url'], 'sha256': row['sha256'], 'size': 123,
                         'filename': row['sha256']}, tmp_path / 'cache')]
    original = tmp_path / 'retained-caller'
    assert candidate.acquire_reach(tmp_path / 'original.whl', 'linux-aarch64', tmp_path / 'cache',
                                   archive=original) == original
    assert len(observed) == 1  # Local-original validation belongs to capture_reach.


def test_collector_uses_canonical_worker_sources_missing_from_host_lock(tmp_path):
    graph = host_receipt(tmp_path)
    wheel = SimpleNamespace(path=tmp_path / 'app.whl')
    value = tomllib.loads(candidate.collector_project(wheel, graph))
    sources = value['tool']['uv']['sources']
    assert sources['amplifier-module-provider-github-copilot']['git'] == 'https://github.com/microsoft/amplifier-module-provider-github-copilot'
    assert sources['example-host']['rev'] == 'a' * 40
    assert 'amplifier-unified @ ' + wheel.path.as_uri() in value['project']['dependencies']


@pytest.mark.parametrize('target,expected', [(target, 1) for target in (
    'darwin-aarch64', 'darwin-x86_64', 'linux-aarch64', 'linux-x86_64',
    'windows-aarch64', 'windows-x86_64')] + [('all', 6), ('unknown-target', 0)])
def test_workflow_selects_only_requested_native_targets(tmp_path, target, expected):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    command = workflow['jobs']['select-targets']['steps'][0]['run']
    script = command.split("python3 - <<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    output = tmp_path / 'outputs'
    result = subprocess.run([sys.executable, '-c', script], capture_output=True,
                            env=dict(os.environ, SELECTED_TARGET=target, GITHUB_OUTPUT=str(output)))
    if not expected:
        assert result.returncode != 0 and not output.exists()
    else:
        assert result.returncode == 0
        values = {name: json.loads(value) for name, value in
                  (line.split('=', 1) for line in output.read_text().splitlines())}
        rows = values['matrix']['include']
        assert len(rows) == expected
        assert target == 'all' or rows[0]['target'] == target
        for row in rows:
            assert row['configurationGroup'] == ('windows' if row['target'].startswith('windows-') else 'default')
        groups = {row['configurationGroup'] for row in values['configurations']['include']}
        assert groups == {row['configurationGroup'] for row in rows}
        assert len(values['configurations']['include']) == len(groups)
        # Public signer/retained-worker selectors use this original job identity.
        assert workflow['jobs']['native']['name'] == 'native (${{ matrix.target }}, ${{ matrix.runner }}, ${{ matrix.architecture }})'
        assert workflow['jobs']['freeze']['name'] == "${{ matrix.configurationGroup == 'windows' && 'freeze-windows' || 'freeze' }}"


def test_native_workflow_binds_engines_before_build_and_retains_finite_originals(tmp_path):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    events = workflow.get('on', workflow.get(True))
    for event in ('workflow_dispatch', 'workflow_call'):
        option = events[event]['inputs']['macos_engine_deployment_target']
        assert option['type'] == 'string' and option['required'] is False and 'default' not in option
    native = workflow['jobs']['native']
    step = next(row for row in native['steps'] if row.get('name') == 'Materialize native wheels and seal the complete payload')
    command = step['run']
    preparation = 'python -B scripts/build_sandbox_engines.py '
    prerequisites = 'uv pip install --python "$producer_python" \'setuptools==68.1.2\' \'wheel==0.42.0\''
    assert 'producer_python="$(python -c \'import sys; print(sys.executable)\')"' in command
    assert prerequisites in command.split('if [[ "$RUNNER_OS" != Windows ]]; then\n', 1)[1].split('\nfi', 1)[0]
    assert command.index(prerequisites) < command.index(preparation)
    certificate_setup = 'uv pip install --python "$producer_python" \'certifi==2026.10.19\''
    assert certificate_setup in command.split('if [[ "$RUNNER_OS" == macOS ]]; then\n', 1)[1].split('\nfi', 1)[0]
    assert command.index(certificate_setup) < command.index(preparation)
    assert 'Install Certificates.command' in command
    assert command.index(certificate_setup) < command.index('PIP_NO_INDEX=1 sh -e "$certificate_command"') < command.index(preparation)
    assert command.count(preparation) == 1
    assert command.index(preparation) < command.index('python -B scripts/build_consumer_candidate.py ')
    assert '--application-source "$APPLICATION_SOURCE"' in command
    assert '--application-distributions original-distributions' in command
    assert '--sandbox-engine-prefix ' in command and '--sandbox-engine-receipt ' in command
    assert step['env']['MACOS_ENGINE_DEPLOYMENT_TARGET'] == '${{ inputs.macos_engine_deployment_target }}'
    assert all('build_sandbox_engines.py' not in row.get('run', '') for row in workflow['jobs']['freeze']['steps'])
    artifact = next(row for row in native['steps'] if row.get('name') == 'Retain exact candidate assets and finite producer evidence')
    assert artifact['if'] == 'always()'
    retained = [line.strip() for line in artifact['with']['path'].splitlines() if 'sandbox-engine' in line]
    assert retained == ['${{ runner.temp }}/native-consumer/sandbox-engines/preparation.json',
                        '${{ runner.temp }}/native-consumer/sandbox-engines/build-receipt.json',
                        '${{ runner.temp }}/native-consumer/sandbox-engines/work/logs/attempt-*.json']
    retain = next(row for row in native['steps'] if row.get('name') == 'Retain finite engine preparation evidence')
    assert retain['if'] == 'always()'
    script = retain['run'].split("python - <<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    originals = {'preparation.json': b'preparation', 'build-receipt.json': b'receipt',
                 'work/logs/attempt-001.json': b'original failure'}
    for name, value in {**originals, 'work/logs/001-001.log': b'compiler log', 'sources/source.c': b'source'}.items():
        path = tmp_path / 'sandbox-engines' / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
    subprocess.run([sys.executable, '-c', script], env=dict(os.environ, RUNNER_TEMP=str(tmp_path)), check=True)
    output = tmp_path / 'native-consumer/sandbox-engines'
    assert {p.relative_to(output).as_posix(): p.read_bytes() for p in output.rglob('*') if p.is_file()} == originals
    assert all(line.strip().startswith('${{ runner.temp }}/native-consumer/')
               for line in artifact['with']['path'].splitlines())


def application_fixture(tmp_path):
    checkout = tmp_path/'application'; checkout.mkdir()
    declaration = checkout/'amplifier_web/runtime_deps/pyproject.toml'
    declaration.parent.mkdir(parents=True)
    raw = b'[project]\nname="selected-worker"\nversion="1"\nrequires-python=">=3.13"\ndependencies=["selected-library==2"]\n[tool.uv]\nsources={}\n'
    declaration.write_bytes(raw)
    subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
    subprocess.run(['git', '-C', str(checkout), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Selected application'], check=True)
    source = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
    wheel = tmp_path/'selected.whl'
    with zipfile.ZipFile(wheel, 'w') as z:
        z.writestr('amplifier_web/runtime_deps/pyproject.toml', raw)
    return checkout, source, SimpleNamespace(path=wheel, version='1.0.0', sha256=candidate.digest(wheel)), raw


@pytest.fixture
def producer_checkout(tmp_path, monkeypatch):
    """Real unit-fixture identity, independent of the runner's source snapshot."""
    root = tmp_path / 'producer'
    # The pipeline is mocked by each caller. Retain its actual command input and
    # a distinct producer declaration so accidental application fallback is visible.
    for relative in ('scripts/collect_consumer_inputs.py',
                     'amplifier_web/runtime_deps/pyproject.toml'):
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((candidate.ROOT / relative).read_bytes())
    subprocess.run(['git', 'init', '-q', str(root)], check=True)
    subprocess.run(['git', '-C', str(root), 'add', '.'], check=True)
    subprocess.run(['git', '-C', str(root), '-c', 'user.name=Test', '-c',
                    'user.email=test@example.invalid', 'commit', '-qm', 'Unit producer inputs'], check=True)
    source = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    monkeypatch.setattr(candidate, 'ROOT', root)
    return root, source


@pytest.mark.parametrize('change', ['none', 'source', 'dirty', 'wheel'])
def test_application_declaration_binds_real_checkout_and_original_wheel(tmp_path, change):
    checkout, source, wheel, raw = application_fixture(tmp_path)
    if change == 'source': source = 'a'*40
    if change == 'dirty': (checkout/'amplifier_web/runtime_deps/pyproject.toml').write_bytes(raw+b'# changed\n')
    if change == 'wheel':
        with zipfile.ZipFile(wheel.path, 'w') as z:
            z.writestr('amplifier_web/runtime_deps/pyproject.toml', raw+b'# substituted\n')
    if change == 'none':
        assert candidate.application_manifest(wheel, source, checkout) == raw.decode()
    else:
        with pytest.raises(ValueError): candidate.application_manifest(wheel, source, checkout)


def test_separate_application_never_inherits_producer_runtime_or_source_overrides(
        tmp_path, monkeypatch, producer_checkout):
    producer, producer_source = producer_checkout
    checkout, source, wheel, raw = application_fixture(tmp_path)
    host = tmp_path/'host';host.mkdir();host_receipt(host)
    output = tmp_path/'output';commands=[]
    monkeypatch.setattr(candidate, 'application_wheel', lambda *a: wheel)
    monkeypatch.setattr(candidate.shutil, 'which', lambda *a: sys.executable)
    def run(command, **kwargs):
        commands.append([str(x) for x in command])
        if 'lock' in command: (output/'collector-project/uv.lock').write_text('version=1\n')
    monkeypatch.setattr(candidate, 'run', run)
    candidate.prepare_collection(distributions=tmp_path, host_resolution=host, source=source,
                                 output=output, application_checkout=checkout)
    manifest = tomllib.loads((output/'collector-project/pyproject.toml').read_text())
    assert manifest['project']['dependencies'] == ['selected-library==2', 'amplifier-unified @ '+wheel.path.as_uri()]
    assert '--source-overrides' not in commands[-1]
    assert commands[-1][3] == str(producer / 'scripts/collect_consumer_inputs.py')
    receipt = json.loads((output/'producer-inputs.json').read_text())
    assert receipt['applicationSource'] == source
    assert receipt['producerSource'] == producer_source != source
    assert receipt['workerDeclarationSha256'] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize('freeze_only, frozen', [(False, False), (False, True), (True, True)])
def test_initial_source_choices_cannot_replace_native_frozen_proof(tmp_path, monkeypatch, freeze_only, frozen):
    def unexpected(**kwargs):
        pytest.fail('Invalid source choices must be refused before preparation')
    monkeypatch.setattr(candidate, 'prepare_collection', unexpected)
    with pytest.raises(ValueError, match='initial --freeze-only'):
        candidate.candidate(distributions=tmp_path, host_resolution=tmp_path, source='a' * 40,
                            output=tmp_path / 'new', freeze_only=freeze_only,
                            frozen_sources=tmp_path / 'frozen' if frozen else None,
                            source_overrides=tmp_path / 'choices')
    assert not (tmp_path / 'new').exists()


def test_initial_source_choices_are_captured_and_new_observed_freeze_is_bound(
        tmp_path, monkeypatch, producer_checkout):
    producer, producer_source = producer_checkout
    checkout, source, wheel, raw = application_fixture(tmp_path)
    host = tmp_path / 'host'; host.mkdir(); host_receipt(host)
    output = tmp_path / 'output'; commands = []
    uri = 'git+https://github.com/microsoft/example@main'
    selected = [{'uri': uri, 'revision': 'a' * 40, 'reason': 'Match the selected host lock'}]
    path = tmp_path / 'choices.json'; path.write_text(json.dumps(selected))
    admitted = candidate.source_override_bytes(path)
    monkeypatch.setattr(candidate, 'application_wheel', lambda *a: wheel)
    monkeypatch.setattr(candidate.shutil, 'which', lambda *a: sys.executable)
    def run(command, **kwargs):
        command = [str(value) for value in command]; commands.append(command)
        if 'lock' in command:
            (output / 'collector-project/uv.lock').write_text('version=1\n')
            path.write_text('[]')  # Later input changes cannot alter admitted choices.
        if 'collect' in command:
            assert command[3] == str(producer / 'scripts/collect_consumer_inputs.py')
            supplied = Path(command[command.index('--source-overrides') + 1])
            assert supplied == output / 'source-overrides.json'
            assert supplied.read_bytes() == admitted
            assert '--frozen' not in command
            (output / 'collection').mkdir()
            (output / 'collection/collection.json').write_text(json.dumps({'authored_sources': [
                {'uri': uri + '#subdirectory=behaviors/example.yaml', 'revision': 'a' * 40}]}))
    monkeypatch.setattr(candidate, 'run', run)
    result = candidate.candidate(distributions=tmp_path, host_resolution=host, source=source,
                                 output=output, application_checkout=checkout, freeze_only=True,
                                 source_overrides=path)
    receipt = json.loads((output / 'producer-inputs.json').read_text())
    frozen = output / 'frozen-sources.json'
    assert result['sources'] == 1
    assert receipt['sourceOverridesSha256'] == hashlib.sha256(admitted).hexdigest()
    assert receipt['collectedFrozenSourcesSha256'] == candidate.digest(frozen)
    assert json.loads(frozen.read_text())[0]['revision'] == 'a' * 40
    assert receipt['applicationSource'] == source
    assert receipt['producerSource'] == producer_source != source
    candidate.verify_frozen_inputs(frozen, output / 'runtime-seed.lock', wheel=wheel, source=source,
                                  worker_manifest=raw.decode(), producer=producer_source,
                                  host_graph_sha256=receipt['hostGraphSha256'])


def test_initial_source_choices_preserve_immutable_selector_refusal(tmp_path):
    path = tmp_path / 'choices.json'
    path.write_text(json.dumps([{'uri': 'git+https://github.com/microsoft/example@' + 'b' * 40,
                                'revision': 'a' * 40, 'reason': 'Cannot change an authored commit'}]))
    with pytest.raises(ValueError, match='immutable'):
        candidate.prepare_collection(distributions=tmp_path, host_resolution=tmp_path,
                                     source='a' * 40, output=tmp_path / 'new', source_overrides=path)
    assert not (tmp_path / 'new').exists()


def test_workflow_source_choices_only_feed_initial_freeze():
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    events = workflow.get('on', workflow.get(True))
    for event in ('workflow_dispatch', 'workflow_call'):
        for name in ('source_overrides', 'windows_source_overrides'):
            option = events[event]['inputs'][name]
            assert option['type'] == 'string' and not option.get('required', False)
            assert option.get('default', '') == ''
    freeze = workflow['jobs']['freeze']
    step = next(row for row in freeze['steps'] if 'scripts/build_consumer_candidate.py' in row.get('run', ''))
    assert step['env']['SOURCE_OVERRIDES_JSON'] == (
        "${{ matrix.configurationGroup == 'windows' && inputs.windows_source_overrides || inputs.source_overrides }}")
    assert 'inputs.source_overrides' not in step['run']
    assert 'inputs.windows_source_overrides' not in step['run']
    assert 'source_overrides=(--source-overrides "$RUNNER_TEMP/source-overrides.json")' in step['run']
    assert '"${source_overrides[@]}" --freeze-only' in step['run']
    upload = next(row for row in freeze['steps'] if row.get('uses', '').startswith('actions/upload-artifact@'))
    assert '${{ runner.temp }}/frozen-consumer/source-overrides.json' in upload['with']['path'].splitlines()
    native = workflow['jobs']['native']
    assert 'inputs.source_overrides' not in json.dumps(native)
    assert 'inputs.windows_source_overrides' not in json.dumps(native)
    build = next(row['run'] for row in native['steps'] if 'scripts/build_consumer_candidate.py' in row.get('run', ''))
    assert '--source-overrides' not in build
    assert '--frozen-sources' in build and '--runtime-lock' in build


@pytest.mark.parametrize(('group', 'shared', 'windows', 'expected'), [
    ('default', 'shared', 'windows', 'shared'),
    ('windows', 'shared', 'windows', 'windows'),
    ('windows', 'shared', '', 'shared'),
    ('windows', '', 'windows', 'windows'),
    ('default', '', 'windows', ''),
    ('windows', 'shared', '[]', '[]'),
    ('default', 'shared', '[]', 'shared'),
    ('windows', '', '', ''),
])
def test_workflow_routes_source_choices_per_configuration(group, shared, windows, expected):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    step = next(row for row in workflow['jobs']['freeze']['steps'] if 'scripts/build_consumer_candidate.py' in row.get('run', ''))
    expression = (step['env']['SOURCE_OVERRIDES_JSON'][3:-2].strip()
                  .replace('matrix.configurationGroup', 'group')
                  .replace('inputs.windows_source_overrides', 'windows')
                  .replace('inputs.source_overrides', 'shared')
                  .replace('&&', ' and ').replace('||', ' or '))
    assert eval(expression, {}, {'group': group, 'shared': shared, 'windows': windows}) == expected


@pytest.mark.parametrize('group', ['default', 'windows'])
@pytest.mark.parametrize('selection', ['absent', 'exact', 'malformed', 'not-list', 'not-commit'])
def test_workflow_source_choices_remain_json_and_use_existing_validation(tmp_path, monkeypatch, selection, group):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    step = next(row for row in workflow['jobs']['freeze']['steps'] if 'scripts/build_consumer_candidate.py' in row.get('run', ''))
    script = step['run'].split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
    checkout, source, _wheel, _raw = application_fixture(tmp_path)
    if group == 'windows':
        configuration = checkout / 'components/consumer-runtime.windows.configuration.json'
        configuration.parent.mkdir(exist_ok=True)
        configuration.write_text(json.dumps(declared_configuration()))
        subprocess.run(['git', '-C', str(checkout), 'add', str(configuration)], check=True)
        subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Test', '-c',
                        'user.email=test@example.invalid', 'commit', '-qm', 'Windows configuration'], check=True)
        source = subprocess.check_output(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], text=True).strip()
    marker = tmp_path / 'must-not-execute'
    selected = [{'uri': 'git+https://github.com/microsoft/example@main', 'revision': 'a' * 40,
                 'reason': 'Retain exact source\n$(touch "' + str(marker) + '")'}]
    if selection == 'not-commit':
        selected[0]['revision'] = 'main'
    supplied = {'absent': '', 'malformed': '[', 'not-list': '{}'}.get(selection, json.dumps(selected))
    result = subprocess.run([sys.executable, '-c', script], cwd=checkout, capture_output=True,
                            env=dict(os.environ, GITHUB_SHA=source, RUNNER_TEMP=str(tmp_path),
                                     CONFIGURATION_GROUP=group, SOURCE_OVERRIDES_JSON=supplied))
    assert result.returncode == 0, result.stderr.decode()
    assert not marker.exists()
    captured = tmp_path / 'source-overrides.json'
    if selection == 'absent':
        assert not captured.exists()
        return
    assert captured.read_text() == supplied
    if selection == 'exact':
        assert json.loads(candidate.source_override_bytes(captured)) == selected
        return
    def unexpected(*args, **kwargs):
        pytest.fail('Invalid workflow source choices reached application/build preparation')
    monkeypatch.setattr(candidate, 'application_wheel', unexpected)
    with pytest.raises(ValueError):
        candidate.prepare_collection(distributions=tmp_path, host_resolution=tmp_path, source=source,
                                     output=tmp_path / 'new', source_overrides=captured)
    assert not (tmp_path / 'new').exists()


def declared_configuration():
    return {'schema_version': 1, 'profiles': ['work'],
            'providers': [{'module': 'provider-example',
                           'source': 'git+https://github.com/example/provider@' + 'e' * 40}],
            'behaviors': ['git+https://github.com/example/behavior@' + 'f' * 40]}


def test_collection_captures_declared_features_before_invoking_collector(
        tmp_path, monkeypatch, producer_checkout):
    producer, producer_source = producer_checkout
    checkout, source, wheel, raw = application_fixture(tmp_path)
    host = tmp_path / 'host'; host.mkdir(); host_receipt(host)
    path = tmp_path / 'configuration.json'
    path.write_text(json.dumps(declared_configuration()))
    original = candidate.configuration_bytes(path)
    output = tmp_path / 'output'; commands = []
    monkeypatch.setattr(candidate, 'application_wheel', lambda *a: wheel)
    monkeypatch.setattr(candidate.shutil, 'which', lambda *a: sys.executable)
    def run(command, **kwargs):
        commands.append([str(x) for x in command])
        if 'lock' in command:
            (output / 'collector-project/uv.lock').write_text('version=1\n')
            # A caller changing its input mid-build cannot change the admitted declaration.
            path.write_text('{}')
    monkeypatch.setattr(candidate, 'run', run)
    candidate.prepare_collection(distributions=tmp_path, host_resolution=host, source=source,
                                 output=output, application_checkout=checkout, configuration=path)
    snapshot = output / 'runtime-configuration.json'
    assert snapshot.read_bytes() == original
    assert commands[-1][3] == str(producer / 'scripts/collect_consumer_inputs.py')
    assert commands[-1][commands[-1].index('--configuration') + 1] == str(snapshot)
    assert '--profile' not in commands[-1]
    receipt = json.loads((output / 'producer-inputs.json').read_bytes())
    assert receipt['applicationSource'] == source
    assert receipt['producerSource'] == producer_source != source
    assert receipt['workerDeclarationSha256'] == hashlib.sha256(raw).hexdigest()
    assert receipt['configurationSha256'] == hashlib.sha256(original).hexdigest()


@pytest.mark.parametrize('change', ['none', 'omitted', 'provider', 'behavior'])
def test_frozen_configuration_cannot_change_between_native_targets(tmp_path, change):
    lock = tmp_path / 'runtime-seed.lock'; lock.write_bytes(b'lock')
    frozen = tmp_path / 'frozen-sources.json'; frozen.write_bytes(b'[]')
    path = tmp_path / 'configuration.json'
    declaration = declared_configuration()
    path.write_text(json.dumps(declaration))
    selected = candidate.configuration_bytes(path)
    wheel = SimpleNamespace(sha256='c' * 64)
    receipt = {'source': 'a' * 40, 'applicationSource': 'a' * 40, 'producerSource': 'b' * 40,
               'appWheelSha256': wheel.sha256, 'hostGraphSha256': 'd' * 64,
               'workerDeclarationSha256': hashlib.sha256(b'worker').hexdigest(),
               'runtimeLockSha256': candidate.digest(lock), 'collectedFrozenSourcesSha256': candidate.digest(frozen),
               'configurationSha256': hashlib.sha256(selected).hexdigest()}
    (tmp_path / 'producer-inputs.json').write_text(json.dumps(receipt))
    if change == 'provider':
        declaration['providers'][0]['source'] = 'git+https://github.com/example/provider@main'
    if change == 'behavior':
        declaration['behaviors'] = []
    path.write_text(json.dumps(declaration))
    actual = None if change == 'omitted' else candidate.configuration_bytes(path)
    def verify():
        candidate.verify_frozen_inputs(frozen, lock, wheel=wheel, source='a' * 40,
                                       producer='b' * 40, host_graph_sha256='d' * 64,
                                       worker_manifest='worker', configuration=actual)
    if change == 'none':
        verify()
    else:
        with pytest.raises(ValueError, match='Frozen producer inputs'):
            verify()


def test_configuration_refuses_settings_before_build_resolution(tmp_path, monkeypatch):
    path = tmp_path / 'settings.json'
    path.write_text(json.dumps({**declared_configuration(), 'api_key': 'synthetic-not-a-key'}))
    def unexpected(*a, **k):
        pytest.fail('Invalid feature input reached application/build preparation')
    monkeypatch.setattr(candidate, 'application_wheel', unexpected)
    with pytest.raises(ValueError, match='Configuration needs only'):
        candidate.prepare_collection(distributions=tmp_path, host_resolution=tmp_path, source='a' * 40,
                                     output=tmp_path / 'output', configuration=path)
    assert not (tmp_path / 'output').exists()


@pytest.mark.parametrize('selection', ['committed', 'untracked', 'symlink'])
@pytest.mark.parametrize('group', ['default', 'windows'])
def test_workflow_reads_configuration_from_selected_commit_not_working_file(tmp_path, selection, group):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    step = next(s for s in workflow['jobs']['freeze']['steps'] if 'consumer-runtime.configuration.json' in s.get('run', ''))
    script = step['run'].split("python - <<'PY'\n", 1)[1].split('\nPY', 1)[0]
    repo = tmp_path / 'repo'; repo.mkdir()
    path = repo / ('components/consumer-runtime.windows.configuration.json' if group == 'windows'
                   else 'components/consumer-runtime.configuration.json')
    path.parent.mkdir()
    original = json.dumps(declared_configuration()).encode()
    if selection == 'symlink':
        path.symlink_to('another-file.json')
    else:
        path.write_bytes(original)
    subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    (repo / 'source.txt').write_text('producer')
    subprocess.run(['git', '-C', str(repo), 'add', 'source.txt' if selection == 'untracked' else '.'], check=True)
    subprocess.run(['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    'commit', '-qm', 'Declared features'], check=True)
    source = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    if selection != 'symlink':
        path.write_text('{"not": "the selected configuration"}')
    result = subprocess.run([sys.executable, '-c', script], cwd=repo, capture_output=True,
                            env=dict(os.environ, GITHUB_SHA=source, RUNNER_TEMP=str(tmp_path), CONFIGURATION_GROUP=group))
    captured = tmp_path / 'runtime-configuration.json'
    if selection == 'committed':
        assert result.returncode == 0
        assert captured.read_bytes() == original
    elif selection == 'untracked' and group == 'default':
        assert result.returncode == 0
        assert not captured.exists()
    else:
        assert result.returncode != 0
        assert not captured.exists()


@pytest.mark.parametrize('changed', [None, 'source', 'applicationSource', 'producerSource', 'appWheelSha256',
                                   'hostGraphSha256', 'workerDeclarationSha256', 'runtimeLockSha256', 'collectedFrozenSourcesSha256'])
def test_frozen_inputs_bind_distinct_app_producer_and_original_bytes(tmp_path, changed):
    lock=tmp_path/'runtime-seed.lock';lock.write_bytes(b'original locked inputs')
    frozen=tmp_path/'frozen-sources.json';frozen.write_bytes(b'[]')
    wheel=SimpleNamespace(sha256='c'*64);source='a'*40;producer='b'*40;manifest='original worker'
    receipt={'source':source,'applicationSource':source,'producerSource':producer,'appWheelSha256':wheel.sha256,
             'hostGraphSha256':'d'*64,'workerDeclarationSha256':hashlib.sha256(manifest.encode()).hexdigest(),
             'runtimeLockSha256':candidate.digest(lock),'collectedFrozenSourcesSha256':candidate.digest(frozen)}
    if changed:receipt[changed]='substituted'
    (tmp_path/'producer-inputs.json').write_text(json.dumps(receipt))
    def verify():candidate.verify_frozen_inputs(frozen,lock,wheel=wheel,source=source,worker_manifest=manifest,producer=producer,host_graph_sha256='d'*64)
    if changed:
        with pytest.raises(ValueError,match='Frozen producer inputs'):verify()
    else:verify()


def test_native_workflow_keeps_app_and_producer_checkouts_separate():
    import yaml
    workflow=yaml.safe_load((Path(__file__).parents[1]/'.github/workflows/consumer-host-candidates.yml').read_text())
    for name in ('freeze','native'):
        steps=workflow['jobs'][name]['steps']
        checkouts=[s['with'] for s in steps if s.get('uses','').startswith('actions/checkout')]
        assert checkouts[0]['ref']=='${{ github.sha }}'
        assert checkouts[1]['ref']=='${{ inputs.source }}'
        assert checkouts[1]['path']=='application-source'
        build=next(s['run'] for s in steps if 'scripts/build_consumer_candidate.py' in s.get('run',''))
        assert 'if [[ -n "$APPLICATION_RUN" ]]; then test -f ' in build
        assert '--application-checkout "$GITHUB_WORKSPACE/application-source"' in build


@pytest.mark.parametrize('installed', [True, False])
@pytest.mark.parametrize('target', ['windows-x86_64', 'windows-aarch64', 'linux-x86_64'])
def test_windows_package_only_selection_preserves_package_gates_and_worker_coverage(installed, target):
    import yaml
    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text(),
                         Loader=yaml.BaseLoader)
    for trigger in ('workflow_dispatch', 'workflow_call'):
        selection = workflow['on'][trigger]['inputs']['windows_installed_acceptance']
        assert selection['type'] == 'boolean' and selection['default'] == 'true'
    steps = workflow['jobs']['native']['steps']

    def enabled(step):
        condition = step.get('if', 'true')
        expression = (condition.replace('matrix.target', 'target')
                      .replace('inputs.windows_installed_acceptance', 'installed')
                      .replace('inputs.windows_wheel_cache_run_id', 'cache')
                      .replace('inputs.windows_baseline_scan_run_id', 'baseline_scan')
                      .replace('inputs.windows_baseline_run_id', 'baseline')
                      .replace('&&', ' and ').replace('||', ' or ').replace('!inputs.', 'not inputs.'))
        expression = expression.replace('!installed', 'not installed').replace('true', 'True')
        return bool(eval(expression, {'__builtins__': {}}, dict(target=target, installed=installed,
                    cache='123', baseline='456', baseline_scan='789')))

    named = {step.get('name'): step for step in steps}
    for name in ('Materialize native wheels and seal the complete payload',):
        assert enabled(named[name])  # Full graph/compiler/scan stay in the ordinary builder.
    for name in ('Refresh hosted Defender definitions before building the scanned artifacts',
                 'Reuse original qualified Windows wheel bytes as a hash-checked cache'):
        assert enabled(named[name]) == (target == 'windows-x86_64')
    for name in ('Exercise native Windows installation and owned scheduled host',
                 'Qualify existing classic Setup and retained worker without package-network access',
                 'Validate explicit later baseline scan selection',
                 'Acquire the exact earlier Windows candidate for a fresh baseline trial',
                 'Read the retained baseline compiler source'):
        assert enabled(named[name]) == (target == 'windows-x86_64' and installed)
    worker = named['Check the sealed Windows Work worker without installing a service']
    # Installed acceptance exercises its normal account setup, not every
    # declared provider/profile. The sealed offline closure remains required.
    assert enabled(worker) == (target in {'windows-aarch64', 'windows-x86_64'})
    assert 'consumer_windows_first_chat.py' in worker['run'] and '$LASTEXITCODE -ne 0' in worker['run']
    assert '--configuration-sha256' in worker['run'] and '@configuration' in worker['run']
    artifact = named['Retain exact candidate assets and finite producer evidence']
    assert artifact['if'] == 'always()'
    assert 'first-chat-control' in artifact['with']['path']
    assert 'windows-acceptance-scope.json' in artifact['with']['path']
    assert 'first-chat/configuration-closure-result.json' in artifact['with']['path']


@pytest.mark.parametrize('installed', [True, False])
@pytest.mark.parametrize('repair', [True, False])
def test_same_release_native_repair_is_opt_in_and_requires_installed_acceptance(
        installed, repair, monkeypatch, tmp_path):
    import yaml
    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text(),
                         Loader=yaml.BaseLoader)
    for trigger in ('workflow_dispatch', 'workflow_call'):
        option = workflow['on'][trigger]['inputs']['windows_repair_acceptance']
        assert option['type'] == 'boolean' and option['default'] == 'false'
    steps = {step.get('name'): step for step in workflow['jobs']['native']['steps']}
    step = steps['Record selected Windows acceptance scope']
    assert step['env']['REPAIR_ACCEPTANCE'] == '${{ inputs.windows_repair_acceptance }}'
    script = step['run'].split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    monkeypatch.setenv('INSTALLED_ACCEPTANCE', str(installed).lower())
    monkeypatch.setenv('REPAIR_ACCEPTANCE', str(repair).lower())
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    output = tmp_path / 'native-consumer'
    output.mkdir()
    receipt = output / 'windows-acceptance-scope.json'
    if repair and not installed:
        with pytest.raises(AssertionError, match='requires installed acceptance'):
            exec(compile(script, '<acceptance-scope>', 'exec'), {})
        assert not receipt.exists()
    else:
        exec(compile(script, '<acceptance-scope>', 'exec'), {})
        scope = json.loads(receipt.read_bytes())
        assert scope['sameReleaseRepair'] == ('requested' if repair else 'not-requested')
        assert scope['publicAcceptance'] is False
    native = steps['Exercise native Windows installation and owned scheduled host']
    assert native['env']['REPAIR_ACCEPTANCE'] == '${{ inputs.windows_repair_acceptance }}'
    assert "if ($env:REPAIR_ACCEPTANCE -eq 'true') { $baseline += @('--repair-current') }" in native['run']


@pytest.mark.parametrize('prepare,freeze,selected,cancelled,expected', [
    ('success', 'success', 'success', False, True),
    ('skipped', 'success', 'success', False, True),
    ('skipped', 'failure', 'success', False, False),
    ('skipped', 'skipped', 'success', False, False),
    ('skipped', 'success', 'failure', False, False),
    ('skipped', 'success', 'skipped', False, False),
    ('success', 'success', 'success', True, False),
    ('skipped', 'success', 'success', True, False),
])
def test_native_job_runs_after_reused_application_without_ignoring_failure_or_cancel(
        prepare, freeze, selected, cancelled, expected):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    native = workflow['jobs']['native']
    assert set(native['needs']) == {'freeze', 'select-targets'}
    # Evaluate this small workflow guard with GitHub's implicit ancestor-success
    # rule. A skipped prepare must not suppress a successfully frozen native job.
    condition = native.get('if', 'success()').removeprefix('${{').removesuffix('}}').strip()
    status_check = any(name + '()' in condition for name in ('success', 'failure', 'cancelled', 'always'))
    expression = (condition.replace('needs.freeze.result', 'freeze')
                  .replace('needs.select-targets.result', 'selected')
                  .replace('cancelled()', 'cancelled').replace('always()', 'True')
                  .replace('success()', 'ancestors_succeeded').replace('failure()', 'ancestors_failed')
                  .replace('&&', ' and ').replace('||', ' or ').replace('!', 'not '))
    ancestors_succeeded = prepare == freeze == selected == 'success' and not cancelled
    values = dict(freeze=freeze, selected=selected, cancelled=cancelled,
                  ancestors_succeeded=ancestors_succeeded,
                  ancestors_failed='failure' in (prepare, freeze, selected))
    allowed = (status_check or ancestors_succeeded) and eval(expression.strip(), {'__builtins__': {}}, values)
    assert bool(allowed) is expected


def test_windows_configuration_is_explicit_and_keeps_common_profiles_and_providers():
    root = Path(__file__).parents[1]
    full = candidate.read_configuration(root / 'components/consumer-runtime.configuration.json')
    windows = candidate.read_configuration(root / 'components/consumer-runtime.windows.configuration.json')
    unsupported = {
        'git+https://github.com/microsoft/amplifier-bundle-android-tester@main#subdirectory=behaviors/android-tester.yaml',
        'git+https://github.com/microsoft/amplifier-bundle-ios-tester@main#subdirectory=behaviors/ios-tester.yaml',
        'git+https://github.com/microsoft/amplifier-bundle-terminal-tester@main#subdirectory=behaviors/terminal-tester.yaml',
    }
    assert set(full['behaviors']) - set(windows['behaviors']) == unsupported
    assert windows == {**full, 'behaviors': [uri for uri in full['behaviors'] if uri not in unsupported]}
    assert windows['profiles'] and windows['providers']


@pytest.mark.parametrize('leak', ['none', 'wrong-target', 'wrong-descriptor',
    'source-android', 'source-ios', 'source-terminal', 'module-android', 'module-ios', 'module-terminal'])
def test_workflow_checks_emitted_windows_source_and_wheel_coverage(tmp_path, leak):
    import yaml
    root = Path(__file__).parents[1]
    workflow = yaml.safe_load((root / '.github/workflows/consumer-host-candidates.yml').read_text())
    step = next(s for s in workflow['jobs']['native']['steps']
                if s.get('name') == 'Confirm Windows runtime coverage excludes unsupported platform tools')
    script = step['run'].split("python - <<'PYCODE'\n", 1)[1].rsplit('\nPYCODE', 1)[0]
    assert step['if'] == "matrix.target == 'windows-aarch64' || matrix.target == 'windows-x86_64'"
    payload = tmp_path / 'native-consumer/host'
    (payload / 'runtime').mkdir(parents=True)
    manifest = {'target': 'windows-x86_64', 'runtime': {'sources': 'runtime/sources.json'},
                'build_inputs': {'wheels': [{'name': 'amplifier-module-provider-openai'}]}}
    sources = {'sources': [{'uri': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main'}]}
    if leak.startswith('source-'):
        name = leak.removeprefix('source-')
        # An unrequested transitive source at a fixed revision also refuses;
        # this test does not merely check which behaviors were declared.
        sources['sources'].append({'uri': 'git+https://github.com/microsoft/amplifier-bundle-' + name + '-tester.git@' + 'a' * 40})
    elif leak.startswith('module-'):
        name = leak.removeprefix('module-')
        manifest['build_inputs']['wheels'].append({'name': 'amplifier-module-tool-' + name + '-inspector'})
    elif leak == 'wrong-target':
        manifest['target'] = 'linux-x86_64'
    elif leak == 'wrong-descriptor':
        manifest['runtime']['sources'] = 'other.json'
    (payload / 'bundle.json').write_text(json.dumps(manifest))
    (payload / 'runtime/sources.json').write_text(json.dumps(sources))
    result = subprocess.run([sys.executable, '-c', script], cwd=root, capture_output=True, text=True,
                            env=dict(os.environ, EXPECTED_TARGET='windows-x86_64', RUNNER_TEMP=str(tmp_path)))
    assert (result.returncode == 0) == (leak == 'none'), result.stderr
    if leak.startswith(('source-', 'module-')):
        assert 'unsupported platform source or module' in result.stderr
