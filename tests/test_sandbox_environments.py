"""Sandbox uses ordinary environment authority, resource and request owners."""
from types import SimpleNamespace
import os
import sys

from filelock import FileLock
import pytest

from amplifier_web import task_environments as owner
from amplifier_web import sandbox_environments as sandbox
from amplifier_web import sandbox_environment_worker as worker
from amplifier_web import test_environment_configs as configs
from amplifier_web.service import AppError
from test_configuration_authority import app
from test_coordination_generation import agent
from test_task_environments import scope
from test_sandbox_environment_worker import Library

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Sandbox host transport/private files are POSIX-only; native Windows integration is separate.')


@pytest.fixture
def backend(app, monkeypatch, tmp_path):
    selected = {'stateRoot': str(tmp_path / 'sandbox-state'), 'baselineId': 'ubuntu',
        'baselineRevision': 2, 'name': 'Ubuntu', 'location': 'Build computer',
        'retention': 'persistent', 'network': 'none', 'profile': 'automation'}
    root = tmp_path / 'sandbox-state'
    root.mkdir(mode=0o700)
    config = {'enabled': True, 'backend': 'sandbox', 'installationId': 'a' * 24,
              'commit': 'b' * 40, 'sandbox': selected, 'python': '/managed/python'}
    monkeypatch.setattr(owner, 'configuration', lambda app: (config, 'configured', 'Sandbox configured; guest readiness unchecked'))
    monkeypatch.setattr(owner, 'validate_configuration_value', lambda app, value: (config, 'configured', 'configured'))
    lib = Library()
    original = owner.invoke
    calls = []
    def invoke(config, home, row, action, args, **kwargs):
        calls.append(action)
        lib.value['operation_id'] = row['launchOperationId']
        lib.value['owner'] = row['sandboxOwner']
        return worker.execute_call({'action': action, 'sandbox': config['sandbox'],
            'sandboxBinding': row.get('sandboxBinding'), 'sandboxOwner': row['sandboxOwner'],
            'operationId': row['launchOperationId'], 'argv': args.get('argv'),
            'timeoutSeconds': args.get('timeoutSeconds', 60)}, lib)
    monkeypatch.setattr(owner, 'invoke', invoke)
    return SimpleNamespace(lib=lib, config=config, calls=calls, original=original)


async def start(app, request='sandbox-start'):
    return (await app.dispatch('workspace.environments.start', {
        **scope(app), 'profileId': 'sandbox', 'requestId': request}))['result']


async def act(app, row, operation, request, **extra):
    return (await app.dispatch('workspace.environments.' + operation, {**scope(app),
        'id': row['id'], 'expectedRevision': row['revision'], 'requestId': request, **extra}))['result']


async def test_ordinary_lifecycle_same_owner_duplicate_and_no_source_copy(app, backend):
    first = await start(app)
    row = first['resource']
    assert row['provider'] == 'sandbox' and row['location'] == 'Build computer'
    assert row['sourceCopied'] is False and row['sandbox']['id'] == 'sb-original'
    assert (await start(app))['request'] == first['request']
    executed = await act(app, row, 'execute', 'run', argv=['/bin/echo', 'ok'])
    assert executed['request']['state'] == 'completed'
    stopped = await act(app, executed['resource'], 'stop', 'stop')
    removed = await act(app, stopped['resource'], 'remove', 'remove')
    assert removed['resource']['status'] == 'removed'
    assert backend.calls == ['start', 'execute', 'stop', 'remove']
    assert owner.get(app.data_dir, scope(app)['sessionId'], row['id'])['status'] == 'retired'


async def test_stopped_engine_reference_releases_only_after_confirmed_removal(app, backend, monkeypatch):
    from amplifier_web import application_retention as applications
    from amplifier_web import runtime_environment_retention as retention
    from amplifier_web.sandbox_environments import retained_engine_references
    old = str(app.data_dir / 'applications/old')
    unrelated = str(app.data_dir / 'applications/other')
    prefix = old + '/runtime/sandbox'
    monkeypatch.setattr(applications, 'process_text', lambda: '')
    backend.lib.value['connection']['engine_prefix'] = prefix
    first = await start(app)
    snapshot = applications.references(app.data_dir, [], [old, unrelated])
    assert snapshot['protected'] == [old]
    stopped = await act(app, first['resource'], 'stop', 'stop-engine')
    assert not retention.references_unchanged(snapshot)
    # The SDK's raw stop result has no engine projection; it is not release proof.
    assert retained_engine_references(app.data_dir)['prefixes'] == [prefix]
    assert applications.references(app.data_dir, [], [old, unrelated])['protected'] == [old]
    await act(app, stopped['resource'], 'remove', 'remove-engine')
    assert retained_engine_references(app.data_dir)['prefixes'] == []
    assert applications.references(app.data_dir, [], [old, unrelated])['protected'] == []


async def test_lost_acquire_result_keeps_pre_recorded_engine_dependency(app, backend, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    prefix = str(app.data_dir / 'applications/old/runtime/sandbox')
    backend.config.pop('installationId')
    backend.config.pop('commit')
    backend.config.pop('python')
    backend.config['sandboxPackage'] = worker.included_contract()
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: prefix)
    def interrupted(config, home, row, action, args):
        assert row['sandboxEnginePrefix'] == prefix
        assert sandbox.retained_engine_references(home)['prefixes'] == [prefix]
        raise RuntimeError('lost acquire result')
    monkeypatch.setattr(owner, 'invoke', interrupted)
    result = await start(app)
    assert result['request']['state'] == 'outcome_unknown'
    assert sandbox.retained_engine_references(app.data_dir)['prefixes'] == [prefix]


@pytest.mark.parametrize('readback', ['unavailable', 'installed-tools'])
async def test_acquire_dependency_is_released_only_by_confirmed_public_inspection(app, backend, monkeypatch, readback):
    prefix = str(app.data_dir / 'applications/old/runtime/sandbox')
    for field in ('installationId', 'commit', 'python'):
        backend.config.pop(field)
    backend.config['sandboxPackage'] = worker.included_contract()
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: prefix)
    if readback == 'unavailable':
        def lost(*args, **kwargs):
            raise OSError('inspection interrupted after acquisition')
        monkeypatch.setattr(backend.lib, 'inspect', lost)
    result = await start(app)
    assert [call[0] for call in backend.lib.calls].count('acquire') == 1
    if readback == 'unavailable':
        assert result['request']['state'] == 'outcome_unknown'
        assert sandbox.retained_engine_references(app.data_dir)['prefixes'] == [prefix]
    else:
        assert result['request']['state'] == 'completed'
        assert sandbox.retained_engine_references(app.data_dir)['prefixes'] == []


def test_worker_engine_prefix_comes_from_serving_runtime_not_environment(tmp_path, monkeypatch):
    from amplifier_web import consumer_updates, sandbox_environments as sandbox
    prefix = tmp_path / 'runtime/sandbox'
    prefix.mkdir(parents=True)
    runtime = SimpleNamespace(folder=tmp_path, manifest={'build_inputs': {
        'sandbox_engines': {'path': 'runtime/sandbox'}}})
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home: runtime)
    monkeypatch.setenv('SANDBOX_COMPUTER_ENGINE_PREFIX', '/foreign/input')
    assert sandbox.engine_environment() == {'SANDBOX_COMPUTER_ENGINE_PREFIX': str(prefix)}
    assert sandbox.engine_environment(row={'sandboxEnginePrefix': '/older/runtime/sandbox'}) == {
        'SANDBOX_COMPUTER_ENGINE_PREFIX': '/older/runtime/sandbox'}
    assert sandbox.engine_environment(row={'sandboxEnginePrefix': None}) == {}


def test_engine_reference_read_does_not_initialize_sdk_or_resource_ledger(tmp_path, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    import sys
    monkeypatch.setitem(sys.modules, 'sandbox_computer', None)
    original = list(tmp_path.iterdir())
    assert sandbox.retained_engine_references(tmp_path)['prefixes'] == []
    assert list(tmp_path.iterdir()) == original


def saved_sandbox_setup(home, *, state='outcome_unknown', prefix=None, request='interrupted-setup'):
    from amplifier_web import test_environment_setup as setup
    import hashlib
    identity = hashlib.sha256(('sandbox-settings:' + request).encode()).hexdigest()[:32]
    folder = setup.root(SimpleNamespace(data_dir=home))
    record = {'id': identity,
              'intent': {'action': 'testing.sandbox.setup', 'requestId': request, 'expectedRevision': 'b' * 64},
              'state': state, 'phase': 'preparing-source', 'detail': 'Synthetic setup record',
              'createdAt': 1.0, 'updatedAt': 2.0, 'priorConfiguration': None,
              'stateRoot': str(home / 'sandbox-state'), 'sourceOperationId': 'amplifier-setup-' + identity,
              'sandboxEnginePrefix': prefix}
    path = folder / (identity + '.json')
    setup.write_json(path, record)
    setup.write_json(folder / 'sandbox-latest.json', {'id': identity})
    return path, record


@pytest.mark.parametrize('state', ['accepted', 'running', 'outcome_unknown'])
def test_incomplete_setup_protects_original_engine_until_confirmed_completion(tmp_path, monkeypatch, state):
    from amplifier_web import application_retention as applications
    from amplifier_web import runtime_environment_retention as retention
    from amplifier_web import test_environment_setup as setup
    old, unrelated = str(tmp_path / 'applications/old'), str(tmp_path / 'applications/other')
    prefix = old + '/runtime/sandbox'
    path, record = saved_sandbox_setup(tmp_path, state=state, prefix=prefix)
    monkeypatch.setattr(applications, 'process_text', lambda: '')
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home=None: pytest.fail('Retention selected current engines'))
    snapshot = applications.references(tmp_path, [], [old, unrelated])
    assert snapshot['protected'] == [old]
    assert retention.references_unchanged(snapshot)
    assert sandbox.retained_engine_references(tmp_path)['prefixes'] == [prefix]
    record.update(state='completed', phase='checking-image', updatedAt=3.0)
    setup.write_json(path, record)
    assert not retention.references_unchanged(snapshot)
    assert sandbox.retained_engine_references(tmp_path)['prefixes'] == []
    assert applications.references(tmp_path, [], [old, unrelated])['protected'] == []
    assert setup.read_json(path)['sandboxEnginePrefix'] == prefix, 'Completion retains the original receipt'


def test_confirmed_blocked_setup_releases_engine_without_deleting_failed_record(tmp_path):
    from amplifier_web import test_environment_setup as setup
    prefix = str(tmp_path / 'applications/old/runtime/sandbox')
    path, record = saved_sandbox_setup(tmp_path, prefix=prefix)
    record.update(state='failed', phase='prerequisites', sourceResult={
        'stage': 'blocked', 'reason': 'Synthetic missing prerequisite', 'missingPrerequisites': ['synthetic']})
    setup.write_json(path, record)
    original = path.read_bytes()
    assert sandbox.retained_engine_references(tmp_path)['prefixes'] == []
    assert path.read_bytes() == original


def test_unfinished_setup_without_bundled_engine_has_no_engine_reference(tmp_path):
    path, _ = saved_sandbox_setup(tmp_path, prefix=None)
    original = path.read_bytes()
    assert sandbox.retained_engine_references(tmp_path)['prefixes'] == []
    assert path.read_bytes() == original


@pytest.mark.parametrize('change', ['record', 'directory'])
def test_setup_engine_snapshot_is_invalidated_by_record_or_directory_changes(tmp_path, change):
    from amplifier_web import runtime_environment_retention as retention
    prefix = str(tmp_path / 'applications/old/runtime/sandbox')
    path, _ = saved_sandbox_setup(tmp_path, prefix=prefix)
    snapshot = sandbox.retained_engine_references(tmp_path)
    assert snapshot['prefixes'] == [prefix]
    assert retention.references_unchanged(snapshot)
    if change == 'record':
        # An in-place change leaves the discovery directory untouched.
        folder_before = retention.stat_witness(path.parent)
        path.write_bytes(path.read_bytes() + b' ')
        assert retention.stat_witness(path.parent) == folder_before
    else:
        record_before = retention.stat_witness(path)
        saved_sandbox_setup(tmp_path, prefix=prefix, request='another-setup')
        assert retention.stat_witness(path) == record_before
    assert not retention.references_unchanged(snapshot)


@pytest.mark.parametrize('change', ['record', 'directory'])
def test_setup_engine_reference_change_during_read_refuses_snapshot(tmp_path, monkeypatch, change):
    from amplifier_web import test_environment_setup as setup
    prefix = str(tmp_path / 'applications/old/runtime/sandbox')
    path, _ = saved_sandbox_setup(tmp_path, prefix=prefix)
    read = setup.read_json
    changed = False
    def changing(candidate):
        nonlocal changed
        result = read(candidate)
        if candidate == path and not changed:
            changed = True
            if change == 'record':
                path.write_bytes(path.read_bytes() + b' ')
            else:
                saved_sandbox_setup(tmp_path, prefix=prefix, request='appeared-during-read')
        return result
    monkeypatch.setattr(setup, 'read_json', changing)
    with pytest.raises(ValueError):
        sandbox.retained_engine_references(tmp_path)
    assert changed


@pytest.mark.parametrize('change', ['invalid-json', 'not-object', 'missing-state', 'unknown-state',
                                   'relative-prefix', 'non-string-prefix', 'nonprivate'])
def test_malformed_setup_engine_record_keeps_retention_closed(tmp_path, change):
    from amplifier_web import test_environment_setup as setup
    path, record = saved_sandbox_setup(tmp_path, prefix=str(tmp_path / 'applications/old/runtime/sandbox'))
    if change == 'invalid-json':
        path.write_text('{')
    elif change == 'not-object':
        setup.write_json(path, [])
    elif change == 'nonprivate':
        path.chmod(0o644)
    else:
        if change == 'missing-state':
            record.pop('state')
        elif change == 'unknown-state':
            record['state'] = 'future-unknown-state'
        elif change == 'relative-prefix':
            record['sandboxEnginePrefix'] = 'relative/runtime/sandbox'
        else:
            record['sandboxEnginePrefix'] = 42
        setup.write_json(path, record)
    with pytest.raises(ValueError):
        sandbox.retained_engine_references(tmp_path)


@pytest.mark.parametrize('target', ['windows-aarch64', 'windows-x86_64'])
def test_windows_included_engine_binding_uses_native_sandbox_without_posix_prefix(tmp_path, monkeypatch, target):
    from amplifier_web import consumer_updates
    runtime = SimpleNamespace(folder=tmp_path, manifest={'target': target, 'build_inputs': {
        'sandbox_engines': {'selectionSha256': 'a' * 64, 'path': None}}})
    monkeypatch.setattr(consumer_updates, 'running_runtime', lambda home: runtime)
    monkeypatch.setenv('SANDBOX_COMPUTER_ENGINE_PREFIX', '/foreign/input')
    assert sandbox.engine_prefix(tmp_path) is None
    assert sandbox.engine_environment(tmp_path) == {}
    assert list(tmp_path.iterdir()) == []


async def test_stale_revision_foreign_owner_and_wrong_backend_arguments_do_not_execute(app, backend):
    row = (await start(app))['resource']
    with pytest.raises(AppError, match='changed'):
        await act(app, {**row, 'revision': row['revision'] - 1}, 'execute', 'stale', argv=['true'])
    with pytest.raises(AppError, match='argv'):
        await act(app, row, 'execute', 'command', command='true')
    with pytest.raises(AppError):
        await act(app, row, 'execute', 'mixed', command='true', argv=['true'])
    source, peer = app.state['sessions']
    with pytest.raises(AppError, match='calling conversation'):
        await agent(app, source, 'workspace.environments.execute', {
            **scope(app), 'sessionId': peer['id'], 'id': row['id'],
            'expectedRevision': row['revision'], 'requestId': 'foreign', 'argv': ['true']}, 'foreign')
    assert backend.calls == ['start']


async def test_timeout_receipt_is_not_replayed_or_cleared_by_inspection(app, backend):
    row = (await start(app))['resource']
    backend.lib.execution['timed_out'] = True
    failed = await act(app, row, 'execute', 'lost', argv=['sleep', '99'], timeoutSeconds=1)
    assert failed['request']['state'] == 'outcome_unknown'
    assert (await act(app, row, 'execute', 'lost', argv=['sleep', '99'], timeoutSeconds=1))['request'] == failed['request']
    observed = await act(app, failed['resource'], 'reconcile', 'observe')
    assert observed['resource']['lastOperation'] == failed['request']
    blocked = await act(app, observed['resource'], 'execute', 'do-not-overlap', argv=['true'])
    assert blocked['request']['state'] == 'failed'
    assert backend.calls == ['start', 'execute', 'reconcile']
    assert app.operations.requests.read(scope(app)['sessionId'], 'lost') == failed['request']
    stopped = await act(app, blocked['resource'], 'stop', 'stop')
    assert stopped['request']['state'] == 'completed'
    assert app.operations.requests.read(scope(app)['sessionId'], 'lost') == failed['request']


async def test_unknown_creation_is_only_observed_and_original_receipt_stays_unknown(app, backend, monkeypatch):
    invoke = owner.invoke
    def lost(config, home, row, action, args):
        invoke(config, home, row, action, args)
        raise TimeoutError('lost result')
    monkeypatch.setattr(owner, 'invoke', lost)
    first = await start(app)
    assert first['request']['state'] == 'outcome_unknown'
    monkeypatch.setattr(owner, 'invoke', invoke)
    observed = await act(app, first['resource'], 'reconcile', 'observe')
    assert observed['resource']['sandbox']['id'] == 'sb-original'
    assert backend.calls == ['start', 'reconcile']
    assert app.operations.requests.read(scope(app)['sessionId'], 'sandbox-start') == first['request']


async def test_list_reports_configured_and_does_not_probe_docker(app, backend):
    result = (await app.dispatch('workspace.environments.read', scope(app)))['result']
    assert result['capability']['status'] == 'configured'
    assert result['capability']['profiles'][0]['id'] == 'sandbox'
    assert result['setup']['guestReady'] is False and not backend.calls


@pytest.fixture
def native_desktop(app, backend, monkeypatch):
    from test_sandbox_native_desktop import Library, payload
    selected = {**payload()['sandbox'], 'stateRoot': backend.config['sandbox']['stateRoot']}
    backend.config.clear()
    backend.config.update(enabled=True, backend='sandbox', sandbox=selected,
                          sandboxPackage=worker.included_contract())
    lib = Library()
    def invoke(config, home, row, action, args, **kwargs):
        backend.calls.append(action)
        lib.value.update(owner=row['sandboxOwner'], operation_id=row['launchOperationId'])
        return worker.execute_call({**payload(action), 'sandbox': selected,
            'sandboxBinding': row.get('sandboxBinding'), 'sandboxOwner': row['sandboxOwner'],
            'operationId': row['launchOperationId']}, lib)
    monkeypatch.setattr(owner, 'invoke', invoke)
    return backend, lib


async def test_native_desktop_uses_same_resource_requests_and_explicit_discard(app, native_desktop):
    backend, lib = native_desktop
    first = await start(app)
    row = first['resource']
    assert row['kind'] == 'windows-desktop' and row['lifetime'] == 'disposable'
    assert row['operations'] == ['open', 'reconcile', 'remove']
    assert (await start(app))['request'] == first['request']
    with pytest.raises(AppError, match='cannot retain'):
        await act(app, row, 'stop', 'unsupported-stop')
    with pytest.raises(AppError, match='cannot retain'):
        await act(app, row, 'execute', 'unsupported-execute', argv=['whoami'])
    opened = await act(app, row, 'open', 'open-desktop')
    removed = await act(app, opened['resource'], 'remove', 'discard-desktop')
    assert removed['request']['state'] == 'completed'
    assert removed['resource']['status'] == 'removed'
    assert backend.calls == ['start', 'open', 'remove']
    assert owner.get(app.data_dir, scope(app)['sessionId'], row['id'])['status'] == 'retired'


async def test_native_lost_launch_reconciles_same_operation_without_replaying(app, native_desktop, monkeypatch):
    backend, lib = native_desktop
    invoke = owner.invoke
    def lost(config, home, row, action, args):
        invoke(config, home, row, action, args)
        raise TimeoutError('original response lost')
    monkeypatch.setattr(owner, 'invoke', lost)
    first = await start(app)
    assert first['request']['state'] == 'outcome_unknown'
    monkeypatch.setattr(owner, 'invoke', invoke)
    inspected = await act(app, first['resource'], 'reconcile', 'inspect-original')
    assert inspected['resource']['sandbox']['id'] == lib.value['id']
    assert backend.calls == ['start', 'reconcile']
    assert (await start(app))['request'] == first['request']
    assert app.operations.requests.read(scope(app)['sessionId'], 'sandbox-start') == first['request']


async def test_cancel_boundary_rechecked_after_local_allocation_before_guest(app, backend, monkeypatch):
    allocate = owner.storage.allocate
    def interrupted(home, row, admit):
        allocated = allocate(home, row, admit)
        source = app._session(row['sessionId'], hydrate=False)
        source['interruptionRevision'] = source.get('interruptionRevision', 0) + 1
        return allocated
    monkeypatch.setattr(owner.storage, 'allocate', interrupted)
    result = await start(app)
    assert result['request']['state'] == 'failed'
    assert result['request']['result']['effectAdmitted'] is False
    assert result['resource']['status'] == 'not-started' and not backend.calls
    removed = await act(app, result['resource'], 'remove', 'retire-unadmitted')
    assert removed['resource']['status'] == 'removed' and not backend.calls


async def test_competing_operation_does_not_change_active_owner(app, backend):
    row = (await start(app))['resource']
    before = owner.get(app.data_dir, scope(app)['sessionId'], row['id'])
    lock = app.data_dir / 'workspace-resources' / ('environment-' + row['id'] + '.lock')
    with FileLock(str(lock), timeout=0):
        result = await act(app, row, 'stop', 'busy')
    assert result['request']['result']['code'] == 'environment_lock_contended'
    assert owner.get(app.data_dir, scope(app)['sessionId'], row['id']) == before
    assert backend.calls == ['start']


async def test_active_sandbox_retains_its_installed_provider(app, backend, monkeypatch, tmp_path):
    await start(app)
    from amplifier_web import managed_runner_updates
    monkeypatch.setattr(managed_runner_updates, 'referenced', lambda *args: False)
    folder = tmp_path / 'provider'
    folder.mkdir()
    with pytest.raises(ValueError, match='still owns'):
        owner.remove_installation(app.data_dir, backend.config['installationId'], folder)
    assert folder.is_dir()


async def test_dtu_profile_and_compose_cannot_be_relabelled_as_sandbox(app, backend):
    with pytest.raises(AppError, match='Sandbox profile'):
        await app.dispatch('workspace.environments.start', {**scope(app), 'profileId': 'linux-python', 'requestId': 'wrong-profile'})
    with pytest.raises(AppError, match='Compose'):
        await app.dispatch('workspace.environments.start', {**scope(app), 'profileId': 'sandbox', 'requestId': 'compose', 'composeFile': 'compose.yml'})
    assert not backend.calls


async def test_queued_test_refused_before_request_or_resource_admission(app, backend):
    before = app.test_queue.rows(sid=scope(app)['sessionId'])
    with pytest.raises(AppError, match='Queued test jobs are not supported'):
        await app.dispatch('workspace.tests.submit', {**scope(app), 'requestId': 'queued',
            'profileId': 'linux-python', 'command': 'python -V', 'notify': False})
    assert app.test_queue.rows(sid=scope(app)['sessionId']) == before
    assert app.operations.requests.list(scope(app)['sessionId']) == []
    assert not backend.calls


def test_configuration_requires_existing_managed_installation_and_private_state(tmp_path):
    identity = 'c' * 24
    root = tmp_path / 'smart-tools' / 'installs' / identity
    python = root / 'venv' / 'bin' / 'python'
    python.parent.mkdir(parents=True)
    python.touch()
    state = tmp_path / 'sandbox-state'
    state.mkdir(mode=0o700)
    selected = {'stateRoot': str(state), 'baselineId': 'ubuntu', 'baselineRevision': 2,
        'retention': 'persistent', 'network': 'none', 'profile': 'automation', 'name': 'Ubuntu', 'location': 'This computer'}
    raw = {'enabled': True, 'backend': 'sandbox', 'installationId': identity,
           'commit': 'd' * 40, 'sandbox': selected}
    installed = {'id': identity, 'commit': 'd' * 40, 'repository': sandbox.REPOSITORY,
                 'status': 'installed', 'python': str(python)}
    app = SimpleNamespace(data_dir=tmp_path, smart_tools=SimpleNamespace(state={'installations': [installed]}))
    config, status, _ = sandbox.validate_configuration(app, raw)
    assert status == 'configured'
    assert configs.retain(tmp_path, config) == configs.key(config)
    with pytest.raises(ValueError, match='separate'):
        sandbox.validate_configuration(app, {**raw, 'dockerHost': 'unix:///a.sock'})
    installed['commit'] = 'e' * 40
    with pytest.raises(ValueError, match='Install'):
        sandbox.validate_configuration(app, raw)
    installed['commit'] = 'd' * 40
    state.chmod(0o755)
    with pytest.raises(ValueError, match='private'):
        sandbox.validate_configuration(app, raw)


def included_settings(tmp_path):
    state = tmp_path / 'sandbox-state'
    state.mkdir(mode=0o700)
    return {'enabled': True, 'backend': 'sandbox', 'sandbox': {
        'stateRoot': str(state), 'baselineId': 'ubuntu', 'baselineRevision': 2,
        'retention': 'persistent', 'network': 'none', 'profile': 'automation',
        'name': 'Ubuntu', 'location': 'This computer'}}


@pytest.mark.parametrize('version,status,installed,compatible', [
    ('0.21.0', 'installed', True, True), ('0.21.3', 'installed', True, True),
    ('0.22.0', 'incompatible', True, False), (None, 'missing', False, False),
])
def test_included_package_status_is_local_metadata_not_engine_readiness(monkeypatch, version, status, installed, compatible):
    before = {name for name in sys.modules if name.startswith('sandbox_computer')}
    def metadata(name):
        assert name == 'sandbox-computer'
        if version is None:
            raise sandbox.metadata.PackageNotFoundError(name)
        return version
    monkeypatch.setattr(sandbox.metadata, 'version', metadata)
    result = sandbox.installed_package()
    assert result == {'id': 'sandbox', 'label': 'Sandbox', 'ownership': 'included',
        'package': 'sandbox-computer', 'version': version, 'status': status,
        'installed': installed, 'compatible': compatible}
    assert {name for name in sys.modules if name.startswith('sandbox_computer')} == before


def test_included_configuration_requires_no_tool_registration_or_engine_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.0')
    raw = included_settings(tmp_path)
    app = SimpleNamespace(data_dir=tmp_path)
    config, status, message = sandbox.validate_configuration(app, raw)
    assert status == 'configured' and 'readiness have not been checked' in message
    assert config == {**raw, 'sandboxPackage': worker.included_contract()}
    assert not (tmp_path / 'smart-tools').exists()
    assert sandbox.interpreter(config) == sys.executable
    with pytest.raises(ValueError, match='separate'):
        sandbox.validate_configuration(app, {**raw, 'python': '/untrusted/python'})
    with pytest.raises(ValueError, match='separate'):
        sandbox.validate_configuration(app, {**raw, 'installationId': 'a' * 24})
    (tmp_path / 'sandbox-state').chmod(0o755)
    with pytest.raises(ValueError, match='private'):
        sandbox.validate_configuration(app, raw)


@pytest.mark.parametrize('version', [None, '0.20.0', '0.22.0'])
def test_included_missing_or_incompatible_package_refuses_without_installing(tmp_path, monkeypatch, version):
    def metadata(_):
        if version is None:
            raise sandbox.metadata.PackageNotFoundError('sandbox-computer')
        return version
    monkeypatch.setattr(sandbox.metadata, 'version', metadata)
    with pytest.raises(ValueError, match='Repair Amplifier'):
        sandbox.validate_configuration(SimpleNamespace(data_dir=tmp_path), included_settings(tmp_path))
    assert not (tmp_path / 'smart-tools').exists()


def test_included_saved_instance_uses_current_app_without_an_old_runtime_dependency(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.0')
    monkeypatch.setattr(sandbox.sys, 'executable', '/app/first/bin/python')
    app = SimpleNamespace(data_dir=tmp_path)
    raw = included_settings(tmp_path)
    original, _, _ = sandbox.validate_configuration(app, raw)
    identity = configs.retain(tmp_path, original)
    receipt = tmp_path / 'workspace-resources' / 'backend-configs' / (identity + '.json')
    before = receipt.read_bytes()
    lib = Library()
    lib.value.update(state='stopped')
    request = {'action': 'read', 'operationId': 'operation-one', 'sandboxOwner': 'owner-one',
               'sandbox': original['sandbox'], 'sandboxPackage': original['sandboxPackage']}
    request['sandboxBinding'] = worker.bind(lib.value, request)

    # A later app runs the compatible public reader against the exact retained
    # owner. No obsolete Python, new allocation, acquire or saved-state edit.
    monkeypatch.setattr(sandbox.sys, 'executable', '/app/next/bin/python')
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.1')
    lib.version = lambda: '0.21.1'
    current, _, _ = sandbox.validate_configuration(app, raw)
    resolved = configs.resolve(app, {'backendKey': identity, 'backendConfigRetained': True}, current)
    assert resolved == original and 'python' not in resolved
    assert configs.resolve(app, {'backendKey': identity, 'backendConfigRetained': True}, None) == original
    assert sandbox.interpreter(resolved) == '/app/next/bin/python'
    result = worker.execute_call(request, lib)
    assert result['status'] == 'stopped'
    assert result['sandbox'] == {**request['sandboxBinding'], 'enginePrefix': None}
    assert [call[0] for call in lib.calls] == ['inspect'] and receipt.read_bytes() == before


def test_explicit_managed_interpreter_is_not_retargeted_to_included_package(monkeypatch):
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: pytest.fail('Managed selection is independently owned'))
    assert sandbox.interpreter({'python': '/managed/retained/python'}) == '/managed/retained/python'
    with pytest.raises(ValueError, match='managed interpreter'):
        sandbox.interpreter({'sandboxPackage': worker.included_contract(), 'python': '/other/python'})


def test_included_invocation_uses_current_isolated_python_and_passes_retained_identity(tmp_path, monkeypatch):
    from test_test_environment_worker import allocated
    home, row = allocated(tmp_path)
    row.update(sandboxOwner='original-owner', sandboxBinding={'id': 'original-instance', 'generation': 4})
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.0')
    monkeypatch.setattr(owner, '__file__', str(tmp_path / 'owner.py'))
    monkeypatch.setenv('OPENAI_API_KEY', 'never-forward-this')
    (tmp_path / 'sandbox_environment_worker.py').write_text(
        "import json,os,sys\np=json.load(sys.stdin)\n"
        "print(json.dumps({'ok':True,'python':sys.executable,'isolated':sys.flags.isolated,"
        "'package':p['sandboxPackage'],'instance':p['sandboxBinding'],'owner':p['sandboxOwner'],"
        "'operation':p['operationId'],'leaked':'OPENAI_API_KEY' in os.environ}))\n")
    config = {**included_settings(tmp_path), 'sandboxPackage': worker.included_contract()}
    result = owner.invoke(config, home, row, 'read', {})
    assert result == {'ok': True, 'python': sys.executable, 'isolated': 1,
        'package': worker.included_contract(), 'instance': row['sandboxBinding'],
        'owner': 'original-owner', 'operation': row['launchOperationId'], 'leaked': False}


async def test_sandbox_settings_actions_require_existing_global_authority(app, monkeypatch):
    import asyncio
    from amplifier_web import test_environment_setup as setup
    from test_configuration_authority import grant
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.1')
    calls = []
    def check(folder):
        calls.append(folder)
        return {'ok': True, 'stateRoot': '/private/sandbox', 'choices': [], 'engines': [],
                'guestReady': False, 'reason': 'No prepared images'}
    monkeypatch.setattr(sandbox, 'check_setup', check)
    current = (await app.dispatch('testing.sandbox.read', {}))['result']
    source = app.state['sessions'][0]
    args = {'requestId': 'authorized-check', 'expectedRevision': current['revision']}
    for action in ('check', 'setup', 'select'):
        extra = {'inspectionId': 'a'*32, 'candidateId': 'image-r1'} if action == 'select' else {}
        with pytest.raises(AppError, match='authority'):
            await agent(app, source, 'testing.sandbox.' + action, {**args, **extra}, 'denied-' + action)
    assert calls == []
    await grant(app, ['host_defaults'], ['global'])
    assert (await agent(app, source, 'testing.sandbox.check', args, 'allowed-check'))['accepted']
    await asyncio.gather(*list(app._test_setup_tasks.values()))
    assert calls == [None] and setup.sandbox_snapshot(app)['operation']['state'] == 'completed'


def test_setup_worker_uses_included_isolated_python_without_forwarding_credentials(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.1')
    monkeypatch.setattr(sandbox, '__file__', str(tmp_path / 'owner.py'))
    monkeypatch.setenv('OPENAI_API_KEY', 'never-forward-this')
    (tmp_path / 'sandbox_environment_worker.py').write_text(
        "import json,os,sys\np=json.load(sys.stdin)\n"
        "print(json.dumps({'ok':True,'isolated':sys.flags.isolated,'request':p,"
        "'credentialForwarded':'OPENAI_API_KEY' in os.environ}))\n")
    result = sandbox.check_setup()
    assert result == {'ok': True, 'isolated': 1, 'credentialForwarded': False,
                      'request': {'action': 'setup-check', 'stateRoot': None,
                                  'sandboxPackage': worker.included_contract()}}


@pytest.mark.parametrize('prefix', [None, '/original/runtime/sandbox'])
def test_setup_worker_keeps_original_engine_selection_and_bounded_source_identity(tmp_path, monkeypatch, prefix):
    import json
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.1')
    monkeypatch.setattr(sandbox, '__file__', str(tmp_path / 'owner.py'))
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home=None: pytest.fail('Recovery selected current engines'))
    monkeypatch.setenv('SANDBOX_COMPUTER_ENGINE_PREFIX', '/foreign')
    monkeypatch.setenv('OPENAI_API_KEY', 'not-forwarded')
    (tmp_path / 'sandbox_environment_worker.py').write_text(
        "import json,os,sys\np=json.load(sys.stdin)\n"
        "print(json.dumps({'ok':True,'request':p,'prefix':os.getenv('SANDBOX_COMPUTER_ENGINE_PREFIX'),"
        "'credentialForwarded':'OPENAI_API_KEY' in os.environ}))\n")
    identity = {'rootDevice': 1, 'rootInode': 2, 'registryDevice': 1, 'registryInode': 3}
    result = sandbox.check_setup('/original/state', action='setup-recover', state_identity=identity,
        source_operation='amplifier-setup-' + 'a' * 32, engine_reference={'sandboxEnginePrefix': prefix})
    assert result == {'ok': True, 'prefix': prefix, 'credentialForwarded': False, 'request': {
        'action': 'setup-recover', 'stateRoot': '/original/state',
        'sourceOperationId': 'amplifier-setup-' + 'a' * 32, 'stateIdentity': identity,
        'sandboxPackage': worker.included_contract()}}


async def test_reach_enabled_sandbox_auto_attaches_on_start_reconciles_idempotently_and_detaches_before_stop(
    app, backend, monkeypatch, tmp_path
):
    from amplifier_web import execution_placement as placement
    from amplifier_web import sandbox_guest_reach as sgr
    from test_sandbox_guest_reach import _UnixReachServer

    backend.config['sandbox']['retention'] = 'destroy'
    backend.config['sandbox']['network'] = 'none'
    backend.lib.value['retention'] = 'destroy'
    backend.lib.value['network'] = 'none'
    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': True, 'accelerator': 'hvf'}},
    ]

    server = _UnixReachServer()
    try:
        attach_calls = []
        detach_events = []

        def fake_attach(app_arg, row_arg, config_arg, binding_arg, *, env_id, device_id):
            attach_calls.append((env_id, device_id, binding_arg['id'], binding_arg['generation']))
            bridge = sgr.GuestReachBridge(
                device_id=device_id,
                socket_path=server.socket_path,
                token=server.token,
                target_port=server.target_port,
                instance_id=str(binding_arg['id']),
                owner=str(binding_arg.get('owner') or ''),
                state_root=config_arg['sandbox']['stateRoot'],
                generation=binding_arg.get('generation'),
                disposable=(binding_arg.get('retention') == 'destroy'),
                network_policy=str(binding_arg.get('network') or 'none'),
                vm_isolated=sgr.derive_vm_isolated(accelerator=binding_arg.get('accelerator')),
                session_id=row_arg.get('sessionId'),
                name=str(row_arg.get('sandboxName') or "Amplifier's own computer"),
            )
            readiness = bridge.probe_readiness_sync()
            app_arg.computers.register_guest_bridge(bridge)
            fake_reach = SimpleNamespace(
                local_socket=server.socket_path,
                close=lambda: detach_events.append(('bridge_close', env_id)),
            )
            return sgr.GuestReachAttachment(
                computers=app_arg.computers,
                bridge=bridge,
                reach_bridge=fake_reach,
                health={'status': 'ok'},
                readiness=readiness,
            )

        monkeypatch.setattr(sandbox, '_attach_guest_reach', fake_attach)

        original_invoke = owner.invoke
        order_log = []

        def tracked_invoke(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs):
            if action_arg in ('stop', 'remove'):
                # Detach MUST have happened before stop/remove invoke runs.
                order_log.append((
                    'invoke:' + action_arg,
                    app.computers.environment_guest_attachment(row_arg['id']) is None,
                    len(detach_events),
                ))
            return original_invoke(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs)

        monkeypatch.setattr(owner, 'invoke', tracked_invoke)

        started = await start(app, request='reach-auto-start')
        row = started['resource']
        env_id = row['id']
        sid = scope(app)['sessionId']

        assert len(attach_calls) == 1
        assert attach_calls[0][:2] == (env_id, f'sandbox-vm-{env_id}')
        attachment = app.computers.environment_guest_attachment(env_id)
        assert attachment is not None
        assert attachment.bridge.vm_isolated is True
        assert attachment.bridge.disposable is True
        assert attachment.bridge.network_policy == 'none'
        assert attachment.bridge.session_id == sid
        assert app.computers.project(sid)['devices'] == []

        surfaces = placement.resolve_local_surfaces(app, session_id=sid)
        sb_surface = surfaces['surfaces']['sandbox_vm']
        assert sb_surface['status'] == 'ready'
        assert sb_surface['browserReady'] is True
        assert sb_surface['vmIsolated'] is True
        assert sb_surface['disposable'] is True
        assert sb_surface['networkPolicy'] == 'none'
        assert sb_surface['deviceId'] == f'sandbox-vm-{env_id}'
        assert placement.resolve_local_surfaces(app, session_id='other-session')['surfaces']['sandbox_vm']['status'] != 'ready'

        # Reconcile on an already-attached live VM is idempotent (no churn).
        reconciled = await act(app, row, 'reconcile', 'reach-auto-reconcile')
        assert len(attach_calls) == 1
        assert app.computers.environment_guest_attachment(env_id) is attachment

        # Stop detaches BEFORE owner.invoke('stop') and clears the surface.
        stopped = await act(app, reconciled['resource'], 'stop', 'reach-auto-stop')
        assert order_log == [('invoke:stop', True, 1)]
        assert app.computers.environment_guest_attachment(env_id) is None
        assert app.computers.guest_bridge(f'sandbox-vm-{env_id}') is None
        assert placement.resolve_local_surfaces(app, session_id=sid)['surfaces']['sandbox_vm']['status'] != 'ready'

        removed = await act(app, stopped['resource'], 'remove', 'reach-auto-remove')
        assert removed['resource']['status'] == 'removed'
        assert app.computers.environment_guest_attachment(env_id) is None
    finally:
        server.close()


async def test_non_reach_sandbox_never_attempts_guest_reach_attach(app, backend, monkeypatch):
    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': False, 'accelerator': 'hvf'}},
    ]
    called = []
    monkeypatch.setattr(sandbox, '_attach_guest_reach', lambda *args, **kwargs: called.append(args))

    started = await start(app, request='non-reach-start')
    env_id = started['resource']['id']
    assert started['request']['state'] == 'completed'
    assert called == []
    assert app.computers.environment_guest_attachment(env_id) is None


async def test_observe_detaches_non_running_and_stop_error_still_detaches(app, backend, monkeypatch):
    from amplifier_web import sandbox_guest_reach as sgr
    from test_sandbox_guest_reach import _UnixReachServer

    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': True, 'accelerator': 'hvf'}},
    ]
    server = _UnixReachServer()
    try:
        closed_count = []

        def fake_attach(app_arg, row_arg, config_arg, binding_arg, *, env_id, device_id):
            bridge = sgr.GuestReachBridge(
                device_id=device_id,
                socket_path=server.socket_path,
                token=server.token,
                target_port=server.target_port,
                instance_id=str(binding_arg['id']),
                owner=str(binding_arg.get('owner') or ''),
                state_root=config_arg['sandbox']['stateRoot'],
                generation=binding_arg.get('generation'),
                vm_isolated=True,
                session_id=row_arg.get('sessionId'),
            )
            bridge.probe_readiness_sync()
            app_arg.computers.register_guest_bridge(bridge)
            return sgr.GuestReachAttachment(
                computers=app_arg.computers,
                bridge=bridge,
                reach_bridge=SimpleNamespace(close=lambda: closed_count.append(env_id)),
                health={'status': 'ok'},
            )

        monkeypatch.setattr(sandbox, '_attach_guest_reach', fake_attach)

        started = await start(app, request='obs-detach-start')
        row = started['resource']
        env_id = row['id']
        assert app.computers.environment_guest_attachment(env_id) is not None

        # Wrong-revision stop is refused before admission and must NOT detach the running VM.
        with pytest.raises(AppError, match='changed'):
            await app.dispatch('workspace.environments.stop', {
                **scope(app), 'id': env_id, 'expectedRevision': row['revision'] + 99, 'requestId': 'bad-rev-stop',
            })
        assert app.computers.environment_guest_attachment(env_id) is not None

        # Passive observe seeing a stopped guest auto-detaches stale bridge without re-attaching.
        backend.lib.value['state'] = 'stopped'
        raw_row = owner.get(app.data_dir, scope(app)['sessionId'], env_id)
        observed = sandbox.observe(app, raw_row, backend.config)
        assert observed['observation']['environmentState'] == 'stopped'
        assert app.computers.environment_guest_attachment(env_id) is None
        assert len(closed_count) == 1

        # Reconcile when running again re-attaches cleanly.
        backend.lib.value['state'] = 'running'
        reconciled = await act(app, row, 'reconcile', 'obs-reattach')
        assert app.computers.environment_guest_attachment(env_id) is not None

        # Stop error (outcome_unknown) STILL detaches cleanly.
        original_invoke = owner.invoke

        def failing_stop(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs):
            if action_arg == 'stop':
                raise RuntimeError('lost stop transport')
            return original_invoke(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs)

        monkeypatch.setattr(owner, 'invoke', failing_stop)
        failed_stop = await act(app, reconciled['resource'], 'stop', 'obs-failing-stop')
        assert failed_stop['request']['state'] == 'outcome_unknown'
        assert app.computers.environment_guest_attachment(env_id) is None
        assert len(closed_count) == 2
    finally:
        server.close()


async def test_auto_attach_failure_is_non_fatal_and_cleans_partial_attachment(app, backend, monkeypatch):
    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': True, 'accelerator': 'hvf'}},
    ]
    monkeypatch.setattr(
        sandbox,
        '_attach_guest_reach',
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('guest reach helper timed out')),
    )

    started = await start(app, request='nonfatal-attach-start')
    env_id = started['resource']['id']
    assert started['request']['state'] == 'completed'
    assert started['resource']['status'] == 'running'
    assert app.computers.environment_guest_attachment(env_id) is None
    assert app.computers.guest_bridges() == ()


async def test_refused_remove_preserves_attachment_and_stale_reconcile_detaches(app, backend, monkeypatch):
    from amplifier_web import sandbox_guest_reach as sgr
    from test_sandbox_guest_reach import _UnixReachServer

    reach_enabled = {'flag': True}
    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': reach_enabled['flag'], 'accelerator': 'hvf'}},
    ]
    server = _UnixReachServer()
    try:
        closed_events = []

        def fake_attach(app_arg, row_arg, config_arg, binding_arg, *, env_id, device_id):
            bridge = sgr.GuestReachBridge(
                device_id=device_id,
                socket_path=server.socket_path,
                token=server.token,
                target_port=server.target_port,
                instance_id=str(binding_arg['id']),
                owner=str(binding_arg.get('owner') or ''),
                state_root=config_arg['sandbox']['stateRoot'],
                generation=binding_arg.get('generation'),
                vm_isolated=True,
                session_id=row_arg.get('sessionId'),
            )
            bridge.probe_readiness_sync()
            app_arg.computers.register_guest_bridge(bridge)
            return sgr.GuestReachAttachment(
                computers=app_arg.computers,
                bridge=bridge,
                reach_bridge=SimpleNamespace(close=lambda: closed_events.append(env_id)),
                health={'status': 'ok'},
            )

        monkeypatch.setattr(sandbox, '_attach_guest_reach', fake_attach)

        started = await start(app, request='refused-remove-start')
        row = started['resource']
        env_id = row['id']
        attachment = app.computers.environment_guest_attachment(env_id)
        assert attachment is not None

        # Refused remove (sandbox_not_stopped) leaves the guest running and MUST preserve the live attachment.
        refused = await act(app, row, 'remove', 'refused-remove-while-running')
        assert refused['request']['state'] == 'failed'
        assert refused['request']['result']['code'] == 'sandbox_not_stopped'
        assert refused['resource']['status'] == 'running'
        assert app.computers.environment_guest_attachment(env_id) is attachment
        assert app.computers.guest_bridge(f'sandbox-vm-{env_id}') is attachment.bridge
        assert closed_events == []

        # Reconcile where reachChannel becomes False detaches the stale attachment.
        reach_enabled['flag'] = False
        reconciled_no_reach = await act(app, refused['resource'], 'reconcile', 'reconcile-reach-disabled')
        assert reconciled_no_reach['resource']['status'] == 'running'
        assert reconciled_no_reach['resource']['sandbox']['reachChannel'] is False
        assert app.computers.environment_guest_attachment(env_id) is None
        assert app.computers.guest_bridge(f'sandbox-vm-{env_id}') is None
        assert len(closed_events) == 1

        # Reconcile when reachChannel returns re-attaches cleanly.
        reach_enabled['flag'] = True
        reconciled_back = await act(app, reconciled_no_reach['resource'], 'reconcile', 'reconcile-reach-restored')
        assert app.computers.environment_guest_attachment(env_id) is not None

        # Reconcile where sandboxBinding loses its instance id also detaches the stale attachment.
        original_invoke = owner.invoke

        def invoke_missing_id(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs):
            res = original_invoke(config_arg, home_arg, row_arg, action_arg, args_arg, **kwargs)
            if action_arg == 'reconcile' and isinstance(res.get('sandbox'), dict):
                res = {**res, 'sandbox': {**res['sandbox'], 'id': ''}}
            return res

        monkeypatch.setattr(owner, 'invoke', invoke_missing_id)
        reconciled_no_id = await act(app, reconciled_back['resource'], 'reconcile', 'reconcile-missing-id')
        assert reconciled_no_id['resource']['status'] == 'running'
        assert app.computers.environment_guest_attachment(env_id) is None
        assert app.computers.guest_bridge(f'sandbox-vm-{env_id}') is None
        assert len(closed_events) == 2
    finally:
        server.close()


async def test_try_attach_guest_reach_handles_closing_computers_cleanly(app, backend, monkeypatch):
    from amplifier_web import sandbox_guest_reach as sgr
    from test_sandbox_guest_reach import _UnixReachServer

    backend.lib.baselines = lambda **kwargs: [
        {'id': 'ubuntu', 'revision': 2, 'spec': {'reach_channel': True, 'accelerator': 'hvf'}},
    ]
    server = _UnixReachServer()
    try:
        closed_events = []

        def fake_attach(app_arg, row_arg, config_arg, binding_arg, *, env_id, device_id):
            bridge = sgr.GuestReachBridge(
                device_id=device_id,
                socket_path=server.socket_path,
                token=server.token,
                target_port=server.target_port,
                instance_id=str(binding_arg['id']),
                owner=str(binding_arg.get('owner') or ''),
                state_root=config_arg['sandbox']['stateRoot'],
                generation=binding_arg.get('generation'),
                vm_isolated=True,
                session_id=row_arg.get('sessionId'),
            )
            reach_bridge = SimpleNamespace(close=lambda: closed_events.append('reach-closed'))
            # Simulate close_guest_bridges firing right before attach_environment_guest_reach.
            app_arg.computers.close_guest_bridges()
            return sgr.GuestReachAttachment(
                computers=app_arg.computers,
                bridge=bridge,
                reach_bridge=reach_bridge,
                health={'status': 'ok'},
            )

        monkeypatch.setattr(sandbox, '_attach_guest_reach', fake_attach)
        started = await start(app, request='closing-fence-start')
        env_id = started['resource']['id']
        assert started['request']['state'] == 'completed'
        assert closed_events == ['reach-closed']
        assert app.computers.environment_guest_attachment(env_id) is None
        assert app.computers.guest_bridges() == ()
    finally:
        server.close()


def test_build_guest_reach_engine_worker_tmp_fallback(tmp_path, monkeypatch):
    import tempfile
    from sandbox_computer.engines import qemu as qemu_mod

    state_root = tmp_path / 'sandbox-state'
    state_root.mkdir(mode=0o700)
    host_tmp = tmp_path / 'host-tmp'
    host_tmp.mkdir(mode=0o700)
    worker_tmp = tmp_path / 'worker-tmp'
    worker_tmp.mkdir(mode=0o700)

    monkeypatch.setattr(tempfile, 'gettempdir', lambda: str(host_tmp))
    monkeypatch.setattr(sandbox, '_WORKER_FALLBACK_TMP', worker_tmp)
    if hasattr(qemu_mod, '_MACOS_SOCKET_ROOT_LIMIT'):
        monkeypatch.setattr(qemu_mod, '_MACOS_SOCKET_ROOT_LIMIT', 4096)

    baseline_engine = qemu_mod.QemuEngine(state_root)
    assert baseline_engine.sockets.parent == host_tmp
    sock_dir_name = baseline_engine.sockets.name
    reach_sock_name = baseline_engine.socket('vm-1', 'reach-vm').name

    # 1. Valid private 0700 worker fallback dir containing reach-vm socket is adopted.
    fallback_dir = worker_tmp / sock_dir_name
    fallback_dir.mkdir(mode=0o700)
    (fallback_dir / reach_sock_name).write_bytes(b'')
    resolved = sandbox._build_guest_reach_engine(state_root, 'vm-1')
    assert resolved.sockets == fallback_dir

    # 2. Non-private (0755) fallback dir is rejected fail-closed.
    fallback_dir.chmod(0o755)
    try:
        rejected_mode = sandbox._build_guest_reach_engine(state_root, 'vm-1')
        assert rejected_mode.sockets.parent == host_tmp
    finally:
        fallback_dir.chmod(0o700)

    # 3. Symlinked fallback dir is rejected fail-closed.
    real_target = tmp_path / 'symlink-target'
    real_target.mkdir(mode=0o700)
    (real_target / reach_sock_name).write_bytes(b'')
    (fallback_dir / reach_sock_name).unlink()
    fallback_dir.rmdir()
    fallback_dir.symlink_to(real_target, target_is_directory=True)
    rejected_link = sandbox._build_guest_reach_engine(state_root, 'vm-1')
    assert rejected_link.sockets.parent == host_tmp
