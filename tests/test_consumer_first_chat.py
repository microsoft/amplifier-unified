"""Fixture protocol checks; real packaged-worker acceptance stays in its guest."""
import asyncio
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace

import pytest

from test_service import Runtime
from test_consumer_installation import delivery


FIXTURE = Path(__file__).parent / 'fixtures/consumer_first_chat.py'


@pytest.fixture
def probe():
    # Importing the reusable fixture must not parse CLI input or start a host.
    return runpy.run_path(str(FIXTURE))


def test_work_progress_is_fixed_bounded_monotonic_and_written_once_per_boundary(probe, tmp_path, monkeypatch):
    now = iter(range(100, 200))
    monkeypatch.setitem(probe['record_work_phase'].__globals__, 'time',
                        SimpleNamespace(monotonic=lambda: next(now)))
    result = {'ok': False}
    record = probe['record_work_phase']
    for phase in ('configuration-closure', 'initialization', 'send', 'worker-ready', 'app-close'):
        record(tmp_path, result, 100, phase)
        saved = json.loads((tmp_path / 'first-chat-result.json').read_text())
        assert saved['ok'] is False and saved['progress']['phase'] == phase
    before = (tmp_path / 'first-chat-result.json').read_bytes()
    record(tmp_path, result, 100, 'worker-ready')  # repeated runtime status is not a log stream
    assert (tmp_path / 'first-chat-result.json').read_bytes() == before
    assert list(saved['progress']['startedSeconds'].values()) == [0, 1, 2, 3, 4]
    assert set(saved['progress']) == {'phase', 'startedSeconds'}
    assert all(isinstance(value, (int, float)) for value in saved['progress']['startedSeconds'].values())
    with pytest.raises(ValueError, match='fixed Work'):
        record(tmp_path, result, 100, 'private exception text or arbitrary path')
    assert (tmp_path / 'first-chat-result.json').read_bytes() == before
    assert not (tmp_path / 'first-chat-result.tmp').exists()


def test_interrupted_progress_publication_retains_previous_complete_receipt(probe, tmp_path, monkeypatch):
    record = probe['record_work_phase']; result = {'ok': False}
    record(tmp_path, result, probe['time'].monotonic(), 'initialization')
    before = (tmp_path / 'first-chat-result.json').read_bytes()
    def interrupted(_path, _target):
        raise OSError('synthetic interruption before replacement')
    monkeypatch.setattr(Path, 'replace', interrupted)
    with pytest.raises(OSError): record(tmp_path, result, probe['time'].monotonic(), 'session-create')
    assert (tmp_path / 'first-chat-result.json').read_bytes() == before
    assert json.loads(before)['progress']['phase'] == 'initialization'


@pytest.mark.asyncio
@pytest.mark.parametrize('boundary', ['initialization', 'session-create'])
async def test_work_progress_precedes_initialization_and_session_wait(probe, tmp_path, monkeypatch, boundary):
    import ast
    from amplifier_web import management, runtime, service
    class Interrupted(Exception): pass
    result = {'ok': False}
    started = probe['time'].monotonic()
    phase = lambda name: probe['record_work_phase'](tmp_path, result, started, name)
    def stop_at_boundary():
        saved = json.loads((tmp_path / 'first-chat-result.json').read_text())
        assert saved['progress']['phase'] == boundary and saved['ok'] is False
        raise Interrupted
    class App:
        def __init__(self, *_args, **_kwargs):
            if boundary == 'initialization': stop_at_boundary()
            self.app_bridge = object()
        async def dispatch(self, *_args): stop_at_boundary()
    monkeypatch.setattr(runtime, 'RuntimeManager', lambda **_kw: SimpleNamespace())
    monkeypatch.setattr(service, 'AppService', App)
    monkeypatch.setattr(management, 'Management', lambda _app: object())
    # Execute the actual contained Work body without native setup or a provider.
    packaged = next(node for node in ast.parse(FIXTURE.read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == 'packaged_main')
    body = next(node for node in packaged.body if isinstance(node, ast.AsyncFunctionDef) and node.name == 'main')
    scope = {**probe['packaged_main'].__globals__, 'phase': phase, 'state': tmp_path, 'workspace': tmp_path}
    exec(compile(ast.Module(body=[body], type_ignores=[]), str(FIXTURE), 'exec'), scope)
    with pytest.raises(Interrupted): await scope['main']()
    assert json.loads((tmp_path / 'first-chat-result.json').read_text())['progress']['phase'] == boundary


def response(fixture, path='/v1/responses', method='POST'):
    connection = http.client.HTTPConnection('127.0.0.1', fixture.server.server_port, timeout=5)
    try:
        connection.request(method, path, json.dumps({'model': 'gpt-4.1-mini', 'input': []}))
        reply = connection.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        connection.close()


def test_default_synthetic_inference_preserves_protocol(probe):
    fixture = probe['InferenceFixture']().start()
    try:
        assert response(fixture, '/v1/models', 'GET')[1]['data'][0]['id'] == 'gpt-4.1-mini'
        assert response(fixture, '/v1/responses/input_tokens')[1]['input_tokens'] == 2000
        status, body = response(fixture)
        assert status == 200 and body['status'] == 'completed'
        assert body['output'][0]['content'][0]['text'] == probe['MARKER']
        assert body['usage']['total_tokens'] == 2010
        assert len(fixture.requests) == 3 and not fixture.timed_out
    finally:
        fixture.close()
    assert not fixture.thread.is_alive()


def test_written_default_settings_are_the_original_work_provider_shape(probe, tmp_path):
    import yaml
    probe['write_synthetic_settings'](tmp_path, 18463)
    value = yaml.safe_load((tmp_path / 'settings.yaml').read_text())
    assert value == {'bundle': {'active': 'work'}, 'config': {'providers': [{
        'module': 'provider-openai',
        'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main',
        'config': {'api_key': 'consumer-unused-synthetic-key',
                   'default_model': 'gpt-4.1-mini',
                   'base_url': 'http://127.0.0.1:18463/v1',
                   'use_streaming': False, 'max_retries': 0}}]}}


def test_actual_provider_request_stays_held_until_release(probe):
    fixture = probe['InferenceFixture'](held=True).start()
    try:
        with ThreadPoolExecutor() as executor:
            pending = executor.submit(response, fixture)
            assert fixture.entered.wait(2) and not pending.done()
            fixture.release.set()
            assert pending.result(timeout=2)[0] == 200
        assert len(fixture.requests) == 1 and not fixture.timed_out
    finally:
        fixture.close()


def test_expired_hold_is_a_failure_not_a_successful_response(probe):
    fixture = probe['InferenceFixture'](held=True, hold_timeout=.02).start()
    try:
        status, body = response(fixture)
        assert status == 503 and 'error' in body and fixture.timed_out
    finally:
        fixture.close()


@pytest.mark.parametrize('timeout', [0, -1, 91])
def test_hold_bound_cannot_expand(probe, timeout):
    with pytest.raises(ValueError, match='bounded'):
        probe['InferenceFixture'](hold_timeout=timeout)


def test_packaged_cli_is_default_and_lifecycle_is_linux_only(probe, monkeypatch):
    args = ['--payload', '/owned/runtime', '--manifest-sha256', 'a' * 64, '--output', '/owned/result']
    assert not probe['arguments'](args).lifecycle_wait
    monkeypatch.setattr('sys.platform', 'linux')
    with pytest.raises(SystemExit):
        probe['arguments']([*args, '--lifecycle-wait'])
    qualified = [*args, '--lifecycle-wait', '--qualified-home', '/owned/app']
    assert probe['arguments'](qualified).qualified_home == Path('/owned/app')
    monkeypatch.setattr('sys.platform', 'darwin')
    with pytest.raises(SystemExit):
        probe['arguments'](qualified)


def test_fresh_posix_cli_requires_bound_archive_and_keeps_qualified_modes_distinct(probe, monkeypatch):
    monkeypatch.setattr(sys, 'platform', 'linux')
    base = ['--payload', '/owned/runtime', '--manifest-sha256', 'a' * 64, '--output', '/owned/result']
    original = ['--archive', '/owned/original.zip', '--archive-sha256', 'b' * 64]
    assert probe['arguments']([*base, *original]).archive == Path('/owned/original.zip')
    for extra in (original[:2], original[2:], [*original, '--qualified-home', '/owned/app'],
                  [*original, '--lifecycle-wait']):
        with pytest.raises(SystemExit): probe['arguments']([*base, *extra])
    monkeypatch.setattr(sys, 'platform', 'win32')
    with pytest.raises(SystemExit): probe['arguments']([*base, *original])


@pytest.mark.skipif(os.name == 'nt', reason='POSIX canonical installation owner')
def test_bare_posix_home_refused_before_isolation_or_output(probe, tmp_path):
    args = probe['arguments'](['--payload', str(tmp_path / 'payload'),
        '--manifest-sha256', 'a' * 64, '--output', str(tmp_path / 'output')])
    with pytest.raises(ValueError, match='canonical preparation'):
        probe['packaged_main'](args)
    assert not args.output.exists()


def test_bare_windows_home_refused_before_isolation_or_output(probe, monkeypatch, tmp_path):
    monkeypatch.setattr(sys, 'platform', 'win32')
    args = probe['arguments'](['--payload', str(tmp_path / 'payload'),
        '--manifest-sha256', 'a' * 64, '--output', str(tmp_path / 'output'),
        '--windows-firewall-group', 'AmplifierPackaged-test'])
    with pytest.raises(ValueError, match='owned qualified home'):
        probe['packaged_main'](args)
    assert not args.output.exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX canonical installation owner')
@pytest.mark.parametrize('fault', [None, 'missing-binding', 'changed-launcher', 'foreign-payload', 'output-in-home'])
async def test_posix_qualified_home_uses_actual_setup_owner(probe, tmp_path, delivery, fault):
    from test_consumer_installation import install
    from amplifier_web import consumer_installation as setup
    from amplifier_web.execution_suspension import packaged_binding
    root, _ = await install(tmp_path, delivery)
    home, task = root / 'app', tmp_path / 'work-proof'
    runtime = setup.baseline_runtime(home)
    payload = runtime.folder
    if fault == 'missing-binding': (home / setup.BINDING).unlink()
    elif fault == 'changed-launcher': (root / 'bin/amplifier').write_text('changed')
    elif fault == 'foreign-payload': payload = tmp_path / 'input'
    elif fault == 'output-in-home': task = home / 'work-proof'
    if fault:
        with pytest.raises((OSError, ValueError)):
            probe['qualified_home'](home, payload, runtime.sha256, task)
    else:
        assert probe['qualified_home'](home, payload, runtime.sha256, task) == home
        assert packaged_binding(home, runtime)['folder'] == str(payload)
        assert not (home / 'updates/application-active.json').exists()
    assert not task.exists()


@pytest.mark.skipif(os.name == 'nt', reason='POSIX canonical installation owner')
@pytest.mark.parametrize('fault', [None, 'archive-digest', 'existing-installation', 'existing-output'])
def test_fresh_posix_preparation_reenters_exact_canonical_interpreter(
        probe, tmp_path, delivery, monkeypatch, fault):
    from amplifier_web import consumer_installation as setup
    from amplifier_web.consumer_runtime import load_runtime
    from test_consumer_updates import fake_runner
    archive, selected, rows = delivery
    payload, task = tmp_path / 'input', tmp_path / 'work-proof'
    root = task.with_name(task.name + '-installation')
    runtime = load_runtime(payload, expected_sha256=selected['manifestSha256'])
    runner, calls = fake_runner(rows)
    prepare = setup.prepare
    async def with_probe(*args, **kwargs):
        return await prepare(*args, **kwargs, run=runner)
    monkeypatch.setattr(setup, 'prepare', with_probe)
    monkeypatch.setattr(sys, 'executable', str(runtime.python))
    args = probe['arguments'](['--payload', str(payload), '--manifest-sha256', selected['manifestSha256'],
        '--output', str(task), '--archive', str(archive), '--archive-sha256', selected['sha256'],
        '--configuration', str(tmp_path / 'declaration.json'), '--configuration-sha256', 'c' * 64,
        '--linux-host-network-namespace', 'net:[123]'])
    if fault == 'archive-digest': args.archive_sha256 = '0' * 64
    elif fault == 'existing-installation': root.mkdir()
    elif fault == 'existing-output': task.mkdir()
    class Reentered(BaseException): pass
    executed = []
    def execute(program, argv, env):
        executed.append((program, argv, env))
        raise Reentered
    monkeypatch.setattr(os, 'execve', execute)
    if fault:
        with pytest.raises((OSError, ValueError)):
            probe['prepare_posix_installation'](args, payload, selected['manifestSha256'], task)
        assert not executed and not calls
    else:
        with pytest.raises(Reentered):
            probe['prepare_posix_installation'](args, payload, selected['manifestSha256'], task)
        assert len(calls) == 2 and len(executed) == 1
        prepared = setup.baseline_runtime(root / 'app')
        program, argv, env = executed[0]
        assert program == str(prepared.python) and argv[:3] == [program, '-B', '-I']
        assert argv[argv.index('--qualified-home') + 1] == str(root / 'app')
        assert argv[argv.index('--payload') + 1] == str(prepared.folder)
        assert argv[argv.index('--output') + 1] == str(task) and not task.exists()
        assert argv[argv.index('--configuration-sha256') + 1] == 'c' * 64
        assert argv[argv.index('--linux-host-network-namespace') + 1] == 'net:[123]'
        assert '--archive' not in argv and env['AMPLIFIER_CONSUMER_BUNDLE'] == str(prepared.folder)
        assert setup.record(root / 'app')['startupRegistered'] is False


def test_declaration_requires_original_digest_before_fixture_effects(probe, tmp_path):
    base = ['--payload', str(tmp_path / 'payload'), '--manifest-sha256', 'a' * 64, '--output', str(tmp_path / 'output')]
    configuration = tmp_path / 'configuration.json'
    configuration.write_text('{}')
    with pytest.raises(SystemExit):
        probe['arguments']([*base, '--configuration', str(configuration)])
    args = probe['arguments']([*base, '--configuration', str(configuration), '--configuration-sha256', '0' * 64])
    with pytest.raises(ValueError, match='producer binding'):
        probe['packaged_main'](args)
    assert not args.output.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize('problem', [None, 'coverage', 'profile', 'installation', 'missing-wheel',
                                  'foreign-package', 'missing-provider', 'missing-import'])
async def test_declared_closure_collects_all_profiles_and_imports_without_provider_calls(probe, tmp_path, monkeypatch, problem):
    import importlib.metadata
    from amplifier_foundation.modules import batch as batch_module
    from amplifier_foundation.modules.install_policy import installation_allowed
    from amplifier_web import consumer_bundles, consumer_runtime
    from amplifier_web.host import config as host_config, session
    payload, shared, workspace, task = (tmp_path / name for name in ('payload', 'shared', 'workspace', 'task'))
    for path in (payload, shared, workspace, task): path.mkdir()
    package = 'amplifier-module-provider-example'
    uri = 'git+https://github.com/example/provider@main'
    configuration = {'schema_version': 1, 'profiles': ['work', 'anchors'],
                     'providers': [{'module': 'provider-example', 'source': uri}],
                     'behaviors': ['git+https://github.com/example/behavior@main#subdirectory=bundle.md']}
    digest = 'a' * 64
    runtime = SimpleNamespace(folder=payload, sha256=digest, local_roots=(),
        manifest={'build_inputs': {'wheels': [] if problem == 'missing-wheel' else [
            {'name': package, 'version': '1.0', 'sha256': 'b' * 64}]}},
        sources=({'root': 'runtime/source', 'packages': [{'path': '.', 'name': package, 'wheel_sha256': 'b' * 64}]},))
    selected, prepared, imported, validated = [], [], [], []
    @contextmanager
    def source_scope():
        selected.append(True)
        try: yield runtime
        finally: selected.pop()
    monkeypatch.setattr(consumer_runtime, 'source_scope', source_scope)
    monkeypatch.setattr(host_config, 'load_config', lambda *_a, **_kw: SimpleNamespace())
    def covered(current, config, profiles):
        assert selected and current is runtime and profiles == configuration['profiles']
        return None if problem == 'coverage' else [uri]
    monkeypatch.setattr(consumer_runtime, 'configuration_references', covered)
    monkeypatch.setattr(batch_module, 'DependencyBatch', lambda: SimpleNamespace(names={}, installed=False, install_count=0))
    async def prepare(where, *, bundle, dependency_batch, profile_catalog, **kwargs):
        assert where == workspace and selected and kwargs['global_only'] is True
        assert installation_allowed() is False
        assert json.loads((shared / 'settings.yaml').read_text())['config']['providers'] == configuration['providers']
        assert not imported  # Composition finishes before any module import.
        prepared.append(bundle)
        profile_catalog[bundle] = {'complete': problem != 'profile', 'supportedLoop': True}
        if problem != 'missing-provider': dependency_batch.names[package] = payload / 'runtime/source'
        if problem == 'installation': dependency_batch.install_count = 1
    monkeypatch.setattr(session, 'prepare_dependencies', prepare)
    def imported_entry():
        assert selected and prepared == configuration['profiles']
        assert installation_allowed() is False
        imported.append('provider-example')
        def mount(*_args): pytest.fail('Provider authentication/mount must not run')
        return mount
    distribution = SimpleNamespace(metadata={'Name': package}, version='1.0',
        locate_file=lambda _: tmp_path if problem == 'foreign-package' else payload / 'python/site-packages',
        entry_points=[] if problem == 'missing-import' else [SimpleNamespace(group='amplifier.modules', name='provider-example', load=imported_entry)])
    monkeypatch.setattr(importlib.metadata, 'distribution', lambda name: distribution)
    monkeypatch.setattr(consumer_bundles, 'validate_bundle', lambda *_args, **_kwargs: validated.append(True))
    call = probe['qualify_configuration'](configuration, 'c' * 64, shared, workspace, task, payload, digest)
    if problem:
        with pytest.raises(RuntimeError): await call
    else:
        report = await call
        assert prepared == ['work', 'anchors'] and imported == ['provider-example']
        assert report['packages'] == [{'name': package, 'version': '1.0'}]
        assert report['dependencyInstallCount'] == 0 and report['behaviorCount'] == 1
        assert report['providerAuthenticationTested'] is False and report['providerProtocolsTested'] is False
    saved = json.loads((task / 'configuration-closure-result.json').read_text())
    assert saved['ok'] is (problem is None) and saved['payloadUnchanged'] is True
    assert saved['manifestSha256'] == digest and not selected and validated == [True]


async def test_declared_closure_accepts_windows_extended_length_source_paths(probe, tmp_path, monkeypatch):
    """Deep packaged modules admitted via \\\\?\\\\ paths on Windows must match sealed wheels."""
    import importlib.metadata
    from amplifier_foundation.modules import batch as batch_module
    from amplifier_web import consumer_bundles, consumer_runtime
    from amplifier_web.host import config as host_config, session

    class _FakeResolved:
        def __init__(self, text):
            self._text = text

        def resolve(self):
            return self

        def __str__(self):
            return self._text

    normalize = probe['_ordinary_resolved_path']
    with monkeypatch.context() as scoped:
        scoped.setitem(probe['qualify_configuration'].__globals__, 'os', SimpleNamespace(name='posix'))
        scoped.setitem(
            probe['qualify_configuration'].__globals__,
            'Path',
            lambda value: value if isinstance(value, _FakeResolved) else Path(value),
        )
        assert normalize(_FakeResolved(r'\\?\C:\Users\runneradmin\payload\sources\mod')) == Path(r'C:\Users\runneradmin\payload\sources\mod')
        assert normalize(_FakeResolved(r'\\?\UNC\server\share\payload\sources\mod')) == Path(r'\\server\share\payload\sources\mod')
        assert normalize(_FakeResolved(r'\\?\Volume{1234}\payload\sources\mod')) == Path(r'\\?\Volume{1234}\payload\sources\mod')

    payload, shared, workspace, task = (tmp_path / name for name in ('payload', 'shared', 'workspace', 'task'))
    for path in (payload, shared, workspace, task):
        path.mkdir()
    package = 'amplifier-module-provider-example'
    uri = 'git+https://github.com/example/provider@main'
    configuration = {'schema_version': 1, 'profiles': ['work'],
                     'providers': [{'module': 'provider-example', 'source': uri}],
                     'behaviors': []}
    digest = 'a' * 64
    runtime = SimpleNamespace(folder=payload, sha256=digest, local_roots=(),
        manifest={'build_inputs': {'wheels': [{'name': package, 'version': '1.0', 'sha256': 'b' * 64}]}},
        sources=({'root': 'runtime/source', 'packages': [{'path': '.', 'name': package, 'wheel_sha256': 'b' * 64}]},))

    @contextmanager
    def source_scope():
        yield runtime

    seen_prefix_inputs = []
    real_strip = consumer_runtime._strip_windows_io_prefix

    def spy_strip(value):
        seen_prefix_inputs.append(value)
        return real_strip(value)

    monkeypatch.setattr(consumer_runtime, '_strip_windows_io_prefix', spy_strip)
    monkeypatch.setattr(consumer_runtime, 'source_scope', source_scope)
    monkeypatch.setattr(host_config, 'load_config', lambda *_a, **_kw: SimpleNamespace())
    monkeypatch.setattr(consumer_runtime, 'configuration_references', lambda *_a, **_kw: [uri])
    monkeypatch.setattr(batch_module, 'DependencyBatch', lambda: SimpleNamespace(names={}, installed=False, install_count=0))
    source_path = payload / 'runtime/source'
    site_path = payload / 'python/site-packages'
    if sys.platform == 'win32':
        source_path_arg = '\\\\?\\' + str(source_path)
        site_path_arg = '\\\\?\\' + str(site_path)
    else:
        source_path_arg = source_path
        site_path_arg = site_path

    async def prepare(where, *, bundle, dependency_batch, profile_catalog, **kwargs):
        profile_catalog[bundle] = {'complete': True, 'supportedLoop': True}
        dependency_batch.names[package] = source_path_arg

    monkeypatch.setattr(session, 'prepare_dependencies', prepare)
    distribution = SimpleNamespace(
        metadata={'Name': package}, version='1.0',
        locate_file=lambda _: site_path_arg,
        entry_points=[SimpleNamespace(group='amplifier.modules', name='provider-example', load=lambda: None)],
    )
    monkeypatch.setattr(importlib.metadata, 'distribution', lambda name: distribution)
    monkeypatch.setattr(consumer_bundles, 'validate_bundle', lambda *_a, **_kw: None)

    report = await probe['qualify_configuration'](configuration, 'c' * 64, shared, workspace, task, payload, digest)
    assert report['ok'] is True
    assert report['packages'] == [{'name': package, 'version': '1.0'}]
    assert len(seen_prefix_inputs) >= 2


@pytest.fixture
async def qualified_generation(tmp_path):
    # Real canonical staging and private receipts; only the tiny package's
    # subprocess import/graph probe is synthetic in these unit tests.
    from test_consumer_updates import payload, fake_runner, SOURCE, TARGET, VERSION
    from amplifier_web.consumer_updates import stage_candidate
    archive, delivery, rows = payload(tmp_path / 'inputs')
    runner, calls = fake_runner(rows)
    subject = tmp_path / 'subject'
    subject.mkdir(mode=0o700)
    home = subject / 'app'
    home.mkdir(mode=0o700)
    stage = await stage_candidate(home, archive, delivery=delivery, revision=SOURCE,
        version=VERSION, target=TARGET, generation='e' * 32, run=runner)
    assert len(calls) == 2
    return SimpleNamespace(home=home, payload=stage['folder'] / 'payload',
        digest=delivery['manifestSha256'], task=subject / 'work',
        proof=stage['folder'] / 'validated.json')


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux ownership boundary')
async def test_linux_qualified_home_uses_actual_stage_owner(probe, qualified_generation):
    from amplifier_web.consumer_runtime import load_runtime
    from amplifier_web.execution_suspension import packaged_binding
    from amplifier_web.application_generations import active
    row = qualified_generation
    assert probe['qualified_home'](row.home, row.payload, row.digest, row.task, lifecycle=True) == row.home
    runtime = load_runtime(row.payload, expected_sha256=row.digest)
    assert packaged_binding(row.home, runtime)['folder'] == str(row.payload)
    assert active(row.home) is None and not row.task.exists()
    with pytest.raises((OSError, ValueError)):
        probe['qualified_home'](row.home, row.payload, row.digest, row.task)


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux ownership boundary')
@pytest.mark.parametrize('fault', ['home', 'payload', 'manifest', 'missing-proof', 'public-proof',
    'proof-link', 'proof-hardlink', 'home-link', 'payload-link', 'proof-selection', 'proof-location',
    'active', 'active-link', 'owner', 'root', 'elevated', 'directory-mode'])
async def test_linux_qualified_home_refuses_foreign_or_unproved_state(
        probe, qualified_generation, monkeypatch, fault):
    row = qualified_generation
    if fault == 'home': row.home = row.home.parent.parent / 'other-app'
    elif fault == 'payload': row.payload = row.home.parent.parent / 'inputs/input'
    elif fault == 'manifest': row.digest = '0' * 64
    elif fault == 'missing-proof': row.proof.unlink()
    elif fault == 'public-proof': row.proof.chmod(0o644)
    elif fault == 'proof-link':
        retained = row.proof.with_name('retained-proof.json')
        row.proof.rename(retained); row.proof.symlink_to(retained)
    elif fault == 'proof-hardlink': os.link(row.proof, row.proof.with_name('retained-proof.json'))
    elif fault == 'home-link':
        retained = row.home.with_name('retained-app')
        row.home.rename(retained); row.home.symlink_to(retained, target_is_directory=True)
    elif fault == 'payload-link':
        alias = row.payload.with_name('alias')
        alias.symlink_to(row.payload, target_is_directory=True); row.payload = alias
    elif fault in {'proof-selection', 'proof-location'}:
        value = json.loads(row.proof.read_text())
        if fault == 'proof-selection': value['consumerBundle']['manifestSha256'] = '0' * 64
        else: value['generation'] = 'f' * 32
        row.proof.write_text(json.dumps(value))
    elif fault in {'active', 'active-link'}:
        pointer = row.home / 'updates/application-active.json'
        if fault == 'active': pointer.write_text('{}')
        else: pointer.symlink_to(row.home / 'absent')
    elif fault in {'owner', 'root'}:
        uid = os.getuid() + 1 if fault == 'owner' else 0
        monkeypatch.setattr(os, 'getuid', lambda: uid)
        monkeypatch.setattr(os, 'geteuid', lambda: uid)
    elif fault == 'elevated': monkeypatch.setattr(os, 'geteuid', lambda: 0)
    elif fault == 'directory-mode': row.payload.parent.chmod(0o777)
    with pytest.raises((OSError, ValueError)):
        probe['qualified_home'](row.home, row.payload, row.digest, row.task, lifecycle=True)
    assert not row.task.exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux path boundary')
def test_lifecycle_payload_alias_is_refused_before_network_or_output(probe, tmp_path):
    payload = tmp_path / 'payload'; payload.mkdir()
    alias = tmp_path / 'alias'; alias.symlink_to(payload, target_is_directory=True)
    output = tmp_path / 'output'
    args = SimpleNamespace(payload=alias, output=output, manifest_sha256='a' * 64, lifecycle_wait=True)
    with pytest.raises(ValueError, match='links or aliases'):
        probe['packaged_main'](args)
    assert not output.exists()


async def test_controlled_target_cannot_enter_an_active_update_owner(probe, tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    service.update_manager = UpdateManager(service)
    service.state['updates']['application']['canInstall'] = True
    try:
        await service.update_manager.lock.acquire()
        with pytest.raises(RuntimeError, match='replacement disabled'):
            probe['controlled_prepared_target'](service)
        assert not service.state['updates'].get('pendingApp')
        service.update_manager.lock.release()
        before = {path.relative_to(tmp_path) for path in tmp_path.rglob('*')}
        target = probe['controlled_prepared_target'](service)
        after = {path.relative_to(tmp_path) for path in tmp_path.rglob('*')}
        assert target['attemptId'].startswith('synthetic-target-')
        assert before == after  # No generation directory or installation receipt.
        with pytest.raises(RuntimeError, match='replacement disabled'):
            probe['controlled_prepared_target'](service)
    finally:
        await service.close()


class ProtocolRuntime(Runtime):
    """Only tests fixture HTTP/persistence wiring; never packaged-worker proof."""
    def __init__(self, inference, marker):
        super().__init__()
        self.inference, self.marker = inference, marker
        self.workers, self.tasks = {}, []

    def _consumer_runtime(self, *args, **kwargs):
        return SimpleNamespace(python='synthetic-fixture-interpreter')

    def _command(self, *args, **kwargs):
        return ['synthetic-fixture-interpreter']

    async def send(self, session, text, input_id, emit):
        sid = session['id']
        ready = asyncio.get_running_loop().create_future()
        ready.set_result({'fixtureProtocolOnly': True})
        self.workers[sid] = {'process': SimpleNamespace(pid=1234, returncode=None),
                             'runtimeOwnerId': 'fixture-protocol-only', 'ready': ready}

        async def finish():
            await emit('runtime.generation', {'sessionId': sid, 'event': 'generation.started',
                'generation_id': 'fixture-generation', 'input_ids': [input_id], 'active_job_ids': []})
            status, body = await asyncio.to_thread(response, self.inference)
            assert status == 200
            await emit('assistant.message', {'sessionId': sid, 'text': self.marker, 'inputId': input_id})
            await emit('runtime.generation', {'sessionId': sid, 'event': 'generation.finished',
                'generation_id': 'fixture-generation', 'input_ids': [input_id], 'text': self.marker,
                'active_job_ids': [], 'disposition': 'manager_turn_finished'})
            await emit('runtime.status', {'sessionId': sid, 'status': 'idle'})

        self.tasks.append(asyncio.create_task(finish()))
        return {'accepted': True}

    async def close(self):
        self.inference.release.set()
        await asyncio.gather(*self.tasks)
        for row in self.workers.values():
            row['process'].returncode = 0


async def test_lifecycle_driver_uses_real_authenticated_routes_and_persisted_actions(probe, tmp_path):
    from aiohttp import web
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.server import create_app
    import socket
    inference = probe['InferenceFixture'](held=True).start()
    runtime = ProtocolRuntime(inference, probe['MARKER'])
    home = tmp_path / 'app'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0)); listener.listen(); listener.setblocking(False)
    port = listener.getsockname()[1]
    config = load_server_config(home)
    config['port'] = port
    save_server_config(home, config)
    app = await create_app(home, workspace=workspace, runtime=runtime, voice=False,
        background_work=False, background_updates=False, preload_providers=False)
    app['service'].state['updates']['application']['canInstall'] = True
    runner = web.AppRunner(app)
    await runner.setup()
    await web.SockSite(runner, listener).start()
    try:
        result = {}
        await probe['exercise_wait_actions'](app, port, workspace, inference, result)
        assert result['admissionRefusals'] == 2 and result['staleCancelRefused']
        assert result['completedGenerations'] == result['providerRequestCount'] == 1
        assert result['draftUnchanged'] and result['protectedStopAndQueueUnchanged']
    finally:
        inference.release.set()
        await runner.cleanup()
        listener.close()
        inference.close()
