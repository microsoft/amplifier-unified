"""Subprocess checks for the browser fixture's isolated metadata boundary."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import venv

import filelock
import pytest
import yaml


SOURCE = Path(__file__).resolve().parents[1]
FIXTURE = SOURCE / 'tests/fixtures/provider_native_ui_server.py'
DRIVER = '''
import importlib.util, json, os, subprocess, sys
from pathlib import Path
fixture_path, source, root, operation, backend = sys.argv[1:]
root = Path(root)
if backend == 'fork-exec': subprocess._USE_POSIX_SPAWN = False
spawn_events = []
def observe_spawn(event, args):
    if event in {'subprocess.Popen', 'os.posix_spawn'}:
        spawn_events.append(event)
        (root / 'launch-events.json').write_text(json.dumps(spawn_events))
sys.addaudithook(observe_spawn)
if operation.startswith('changed-spawn-'):
    original_spawn = os.posix_spawn
    def changed_spawn(executable, argv, environment, **kwargs):
        if operation == 'changed-spawn-environment':
            environment = {**environment, 'OPENAI_API_KEY': 'synthetic-secret'}
        if operation == 'changed-spawn-argument': argv = [*argv, 'unapproved']
        if operation == 'changed-spawn-executable': executable = '/bin/true'
        return original_spawn(executable, argv, environment, **kwargs)
    os.posix_spawn = changed_spawn
spec = importlib.util.spec_from_file_location('provider_native_ui_server', fixture_path)
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
application, policy = fixture.package_origin(root)
sys.path.insert(0, source)
from amplifier_web import decision_accounts
if operation in {'changed-helper', 'wrong-installed-origin'}:
    helper = root / 'decision_account_catalog.py'
    helper.write_bytes((application / helper.name).read_bytes())
    policy['accountCatalog'] = fixture.file_identity(helper)
    if operation == 'wrong-installed-origin':
        policy.update(mode='installed', applicationInstallRoot=source,
            applicationPackages=['amplifier_web'], dependencyPrefixes=[sys.prefix],
            wheelFiles={'amplifier_web/decision_account_catalog.py':
                        fixture.file_identity(application / helper.name)})
        sys.argv[0] = fixture_path
    fixture.save(root / 'origin-policy.json', policy)
fixture.install_guard(root)
if operation == 'catalog' or operation.startswith('changed-spawn-'):
    print(json.dumps(decision_accounts.catalogs()))
else:
    # As the product starts it: also without bytecode writing when this process runs that way.
    command = [sys.executable, '-I', *(['-B'] if sys.dont_write_bytecode else []), policy['accountCatalog']['path']]
    environment = {'LANG': 'C.UTF-8'}
    if operation == 'credentials': environment['OPENAI_API_KEY'] = 'synthetic-secret'
    if operation == 'pythonpath': environment['PYTHONPATH'] = source
    if operation == 'extra-argument': command.append('unapproved')
    if operation == 'other-program': command = [sys.executable, '-c', 'raise SystemExit(0)']
    if operation == 'direct-bootstrap': command = [sys.executable, '-I', fixture_path, '--account-catalog', str(root)]
    if operation == 'direct-posix-bootstrap':
        command = [sys.executable, '-I', fixture_path, '--account-catalog', str(root)]
        os.posix_spawn(command[0], command, environment)
        raise AssertionError('Direct spawn must not reach the helper')
    if operation == 'changed-helper':
        helper.write_text('raise SystemExit("changed helper must not run")')
    flags = {'creationflags-nonzero': 1, 'creationflags-bool': False, 'creationflags-string': '0'}
    options = {'creationflags': flags[operation]} if operation in flags else {}
    subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment, check=True, **options)
'''
METADATA = '''
def catalog():
    return {'schema_version': 2, 'validate': lambda value: None,
            'provider_module': 'provider-catalog-fixture',
            'backends': [{'decision_only': True}],
            'runtime': {'kind': 'hook', 'module': 'hooks-catalog-fixture'}}
'''


@pytest.fixture
def synthetic_provider(monkeypatch):
    spec = importlib.util.spec_from_file_location('native_fixture_metadata', FIXTURE)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    module = types.ModuleType('amplifier_module_provider_native_fixture')
    exec(compile(fixture.PROVIDER, str(FIXTURE) + ':PROVIDER', 'exec'), module.__dict__)
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module.NativeFixtureProvider


async def test_synthetic_provider_models_and_defaults_use_canonical_probe(synthetic_provider):
    from amplifier_web.provider_probe import query
    result = await query({'action': 'providers.models', 'module': 'provider-native-fixture',
                          'config': {'default_model': 'native-model', 'reasoning_effort': 'high'}})
    assert result['models'] == [{'id': 'native-model', 'display_name': 'Native model'}]
    assert result['modelsSupported'] is True
    assert result['modelsProvenance'] == 'simulated'
    assert result['modelListInfo'] == {'version': 1, 'source': 'simulated'}
    assert result['supports'] == {'test': False}
    assert result['info']['defaults'] == {'model': 'native-model', 'reasoning_effort': 'high'}
    assert result['configSchema']['fields'] == [{
        'id': 'reasoning_effort', 'field_type': 'choice',
        'choices': ['low', 'high', 'xhigh'], 'required': False}]


async def test_synthetic_catalog_does_not_claim_real_provider_test(synthetic_provider):
    from amplifier_web.provider_probe import query
    from amplifier_web.probe_diagnostics import HostProbeFailure
    with pytest.raises(HostProbeFailure) as caught:
        await query({'action': 'providers.test', 'module': 'provider-native-fixture', 'config': {}})
    assert caught.value.code == 'not-verifiable'


async def test_metadata_provider_cannot_complete(synthetic_provider):
    with pytest.raises(RuntimeError, match='Metadata-only provider must not execute inference'):
        await synthetic_provider().complete(None)


@pytest.fixture
def presentation_owner(tmp_path):
    import amplifier_web
    from amplifier_web.deployment import DEFAULT_SERVER
    from amplifier_web.instance_branding import InstanceBranding
    spec = importlib.util.spec_from_file_location('native_fixture_presentation', FIXTURE)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture, Path(amplifier_web.__file__).parent, InstanceBranding(tmp_path, DEFAULT_SERVER)


def test_presentation_proof_binds_templates_producer_and_exact_generated_bytes(presentation_owner, tmp_path):
    fixture, application, branding = presentation_owner
    before = list(tmp_path.rglob('*'))
    first = fixture.presentation_proof(application, branding)
    accented = fixture.presentation_proof(application, branding, size=192, accent='abcdef')
    assert first['document']['inputSha256'] == fixture.file_identity(application / 'static/index.html')['sha256']
    assert first['document']['sha256'] == hashlib.sha256(
        branding.document((application / 'static/index.html').read_text()).encode()).hexdigest()
    assert first['document'] == accented['document']
    assert first['producer'] == fixture.file_identity(application / 'instance_branding.py')
    assert first['icon']['markSha256'] == accented['icon']['markSha256']
    assert first['icon']['sha256'] != accented['icon']['sha256']
    assert accented['icon']['sha256'] == hashlib.sha256(branding.icon(192, 'abcdef')).hexdigest()
    manifest = json.loads((application / 'static/manifest.webmanifest').read_text())
    assert accented['manifest']['sha256'] == hashlib.sha256(
        json.dumps(branding.manifest(manifest, 'abcdef')).encode()).hexdigest()
    assert first == fixture.presentation_proof(application, branding)
    assert list(tmp_path.rglob('*')) == before, 'Expected-byte reads must not write listener settings'


@pytest.mark.parametrize('options', [
    {'size': 0}, {'size': 193}, {'size': True}, {'size': '192'},
    {'accent': ''}, {'accent': 'ABCDEF'}, {'accent': 'abcdef&v=other'}, {'accent': ['abcdef']},
])
def test_presentation_proof_rejects_unbounded_or_ambiguous_inputs(presentation_owner, options):
    fixture, application, branding = presentation_owner
    with pytest.raises(ValueError):
        fixture.presentation_proof(application, branding, **options)


@pytest.fixture
def isolated_catalog(tmp_path):
    if sys.platform != 'linux':
        pytest.skip('The native browser fixture requires Linux process identity')
    prefix = tmp_path / 'venv'
    venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
    python = prefix / 'bin/python'
    site = prefix / f'lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages'
    # The account caller's source import closure includes YAML and session_files'
    # filelock. Expose only these packages, not the prepared environment's
    # unrelated decision entrypoints or its entire site-packages.
    for dependency in (yaml, filelock):
        (site / dependency.__name__).symlink_to(
            Path(dependency.__file__).parent, target_is_directory=True)
    metadata = site / 'catalog_fixture-1.0.dist-info'
    metadata.mkdir()
    (metadata / 'METADATA').write_text('Metadata-Version: 2.1\nName: catalog-fixture\nVersion: 1.0\n')
    (metadata / 'entry_points.txt').write_text('[amplifier.decision_backends]\nfixture = catalog_fixture:catalog\n')
    module = site / 'catalog_fixture.py'
    module.write_text(METADATA)
    driver = tmp_path / 'driver.py'
    driver.write_text(DRIVER)
    root = tmp_path / 'evidence'
    root.mkdir()
    # A hostile cwd/PYTHONPATH module must never replace installed metadata.
    shadow = tmp_path / 'catalog_fixture.py'
    shadow.write_text('raise RuntimeError("unapproved source import")\n')

    def run(operation='catalog', backend='default'):
        return subprocess.run([str(python), str(driver), str(FIXTURE), str(SOURCE), str(root), operation, backend],
            cwd=tmp_path, env={**os.environ, 'PYTHONPATH': str(tmp_path),
                               'OPENAI_API_KEY': 'synthetic-parent-secret'},
            capture_output=True, text=True, timeout=20)
    return run, root, module


def records(root, pattern):
    return [json.loads(line) for path in root.glob(pattern) for line in path.read_text().splitlines()]


@pytest.mark.parametrize('backend', ['default', 'fork-exec'])
def test_real_catalog_keeps_isolation_metadata_and_reaping(isolated_catalog, backend):
    run, root, _ = isolated_catalog
    result = run(backend=backend)
    assert result.returncode == 0, result.stderr
    events = json.loads((root / 'launch-events.json').read_text())
    expected_spawn = (backend == 'default' and subprocess._USE_POSIX_SPAWN
                      and getattr(subprocess, '_HAVE_POSIX_SPAWN_CLOSEFROM', False))
    assert events == (['subprocess.Popen', 'os.posix_spawn'] if expected_spawn else ['subprocess.Popen'])
    assert json.loads(result.stdout) == {'provider-catalog-fixture': 'hooks-catalog-fixture'}
    spawned, reaped = records(root, 'account-catalog-*.jsonl')
    assert spawned['event'] == 'spawned' and reaped['event'] == 'reaped'
    assert reaped['returncode'] == 0 and reaped['pid'] == spawned['pid']
    assert not Path(f'/proc/{spawned["pid"]}').exists()
    guard = json.loads((root / f'guard-ready-{spawned["pid"]}.json').read_text())
    assert guard['isolated'] and guard['allowedCommands'] == []
    assert 'PYTHONPATH' not in guard['environmentNames']
    assert 'OPENAI_API_KEY' not in guard['environmentNames']
    loaded = json.loads((root / f'loaded-{spawned["pid"]}.json').read_text())
    assert loaded['script']['sha256'] == hashlib.sha256((SOURCE / 'amplifier_web/decision_account_catalog.py').read_bytes()).hexdigest()
    assert loaded['violations'] == [] and not loaded.get('error')


def test_isolated_catalog_matches_installed_editable_baseline(isolated_catalog):
    run, root, module = isolated_catalog
    site = module.parent
    editable = root.parent / 'installed-editable'
    editable.mkdir()
    module.rename(editable / module.name)
    metadata = site / 'catalog_fixture-1.0.dist-info'
    metadata.rename(editable / metadata.name)
    (site / 'catalog_fixture.pth').write_text(str(editable) + '\n')
    python = root.parent / 'venv/bin/python'
    # Independently observe the installation with the same isolated interpreter.
    # Neither the hostile cwd module nor PYTHONPATH may become an import root.
    baseline = subprocess.run([str(python), '-I', '-c',
                               'import json,sys; print(json.dumps(sys.path))'],
                              cwd=root.parent, env={'PYTHONPATH': str(root.parent)},
                              capture_output=True, text=True, check=True, timeout=10)
    paths = json.loads(baseline.stdout)
    assert str(editable) in paths and str(site) in paths
    assert str(root.parent) not in paths and str(root) not in paths
    result = run()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'provider-catalog-fixture': 'hooks-catalog-fixture'}
    guards = [json.loads(path.read_text()) for path in root.glob('guard-ready-*.json')]
    catalogs = [guard for guard in guards if guard.get('bootstrap')]
    assert len(catalogs) == 1
    assert catalogs[0]['isolated'] and catalogs[0]['pythonPath'] == paths
    assert 'PYTHONPATH' not in catalogs[0]['environmentNames']
    assert 'OPENAI_API_KEY' not in catalogs[0]['environmentNames']


@pytest.mark.parametrize('operation', [
    'credentials', 'pythonpath', 'extra-argument', 'other-program', 'direct-bootstrap',
    'direct-posix-bootstrap', 'creationflags-nonzero', 'creationflags-bool', 'creationflags-string',
])
def test_catalog_exception_does_not_admit_other_launches(isolated_catalog, operation):
    run, root, _ = isolated_catalog
    result = run(operation)
    assert result.returncode != 0
    assert 'Unexpected isolated account catalog launch contract' in result.stderr or 'unlisted subprocess' in result.stderr
    assert records(root, 'account-catalog-*.jsonl') == []


@pytest.mark.parametrize('operation', ['changed-helper', 'wrong-installed-origin'])
def test_changed_or_out_of_install_helper_is_not_executed(isolated_catalog, operation):
    run, root, module = isolated_catalog
    effect = root / 'unapproved-metadata-import'
    module.write_text(f'from pathlib import Path\nPath({str(effect)!r}).touch()\n' + METADATA)
    result = run(operation)
    assert result.returncode != 0
    if operation == 'changed-helper':
        assert 'source identity changed' in result.stderr
        assert records(root, 'account-catalog-*.jsonl') == []
    else:
        spawned, reaped = records(root, 'account-catalog-*.jsonl')
        assert reaped['returncode'] != 0
        assert not Path(f'/proc/{spawned["pid"]}').exists()
        refusal, = records(root, 'origin-refused-*.jsonl')
        assert 'Checkout application import refused' in refusal['error']
    assert not effect.exists()


@pytest.mark.parametrize('operation', ['network', 'subprocess'])
def test_real_metadata_cannot_use_network_or_spawn_children(isolated_catalog, operation):
    run, root, module = isolated_catalog
    effect = root / 'unapproved-effect'
    if operation == 'network':
        body = "import socket; socket.create_connection(('198.51.100.1', 9), timeout=0.1)"
    else:
        body = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {('from pathlib import Path; Path(' + repr(str(effect)) + ').touch()')!r}])"
    module.write_text('def catalog():\n    ' + body + '\n')
    result = run()
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {}  # The real helper drops failed metadata.
    assert not effect.exists()
    refusal = records(root, 'guard-*.jsonl')
    assert len(refusal) == 1
    assert refusal[0]['event'] == ('socket.getaddrinfo' if operation == 'network' else 'subprocess.Popen')


@pytest.mark.skipif(not (subprocess._USE_POSIX_SPAWN and getattr(subprocess, '_HAVE_POSIX_SPAWN_CLOSEFROM', False)),
                    reason='This interpreter does not use posix_spawn with the unchanged close_fds contract')
@pytest.mark.parametrize('operation', ['changed-spawn-environment', 'changed-spawn-argument', 'changed-spawn-executable'])
def test_authorized_catalog_spawn_cannot_change_identity_or_environment(isolated_catalog, operation):
    run, root, _ = isolated_catalog
    result = run(operation)
    assert result.returncode != 0
    assert 'unlisted subprocess' in result.stderr
    assert records(root, 'account-catalog-*.jsonl') == []
    refusal, = records(root, 'guard-*.jsonl')
    assert refusal['event'] == 'os.posix_spawn'
