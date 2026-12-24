"""Host-owned setup receipts; all backend effects are controlled here."""
import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import test_environment_setup as setup
from amplifier_web import task_environments as owner


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(setup.sys, 'platform', 'linux')
    home = tmp_path / 'home'
    home.mkdir(mode=0o700)
    value = SimpleNamespace(data_dir=home, smart_tools=SimpleNamespace(state={'installations': []}, install=AsyncMock(return_value={'id': 'a' * 24, 'commit': owner.DTU_COMMIT, 'extras': []})))
    monkeypatch.setattr(owner, 'configuration', lambda _: (None, 'disabled', 'Not set up'))
    monkeypatch.setattr(owner, 'validate_configuration_value', lambda _, value: (value, 'ready', 'Verified'))
    monkeypatch.setattr(setup, 'inspect_base_image', lambda _: None)
    monkeypatch.setattr(setup, 'discover', lambda: [{'id': 'docker', 'label': 'Docker', 'available': True, 'reason': 'Available', 'executable': '/usr/bin/docker', 'dockerHost': 'unix:///run/docker.sock'}, {'id': 'incus', 'label': 'Incus', 'available': False, 'reason': 'Unavailable'}])
    return value


def args(**extra):
    return {'workspaceId': 'workspace', 'sessionId': 'session', 'requestId': 'setup', 'backend': 'docker', **extra}


def test_shared_schema_allows_docker_default_and_explicit_incus():
    import jsonschema
    definitions = setup.definitions(
        lambda fields, required: {'type': 'object', 'properties': fields, 'required': required},
        lambda maximum: {'type': 'string', 'maxLength': maximum})
    schema = definitions['workspace.environments.setup'][1]
    assert schema['properties']['backend']['default'] == 'docker'
    jsonschema.validate({key: value for key, value in args().items() if key != 'backend'}, schema)
    jsonschema.validate(args(backend='incus'), schema)


async def settle(app):
    await asyncio.gather(*list(app._test_setup_tasks.values()))
    latest = setup.read_json(setup.root(app) / 'latest.json')
    return setup.read_json(setup.root(app) / (latest['id'] + '.json'))


async def test_passive_read_does_not_create_setup_or_install(app):
    result = await setup.read(app)
    assert result['status'] == 'disabled' and result['operation'] is None
    assert not (app.data_dir / 'test-runner-setup').exists()
    app.smart_tools.install.assert_not_called()
    assert 'executable' not in result['backends'][0]
    assert 'dockerHost' not in result['backends'][0]


async def test_setup_returns_before_work_and_reuses_exact_managed_core(app, monkeypatch):
    # A qualified older installation remains available for its existing owners;
    # new setup must still request the current reviewed snapshot.
    previous = {'id': 'b' * 24, 'commit': '8f644b3d8d8b89f0bb3ae9853bb531017dc98a04',
                'status': 'installed', 'extras': []}
    app.smart_tools.state['installations'].append(previous)
    entered, release = asyncio.Event(), asyncio.Event()
    async def backend(base, selected, owned, record, step):
        await step('checking_profile', 'Checking')
        entered.set()
        await release.wait()
        return {**base, 'dockerHost': selected['dockerHost'], 'image': owner.APPROVED_IMAGE}, {'probeRemoved': True, 'offline': True}
    monkeypatch.setattr(setup, 'setup_docker', backend)
    first = await setup.request(app, args(), {'sessionId': 'session'})
    assert first['operation']['state'] == 'accepted'
    await entered.wait()
    duplicate = await setup.request(app, args(), {'sessionId': 'session'})
    assert duplicate['duplicate'] and duplicate['operation']['id'] == first['operation']['id']
    with pytest.raises(ValueError, match='already in progress'):
        await setup.request(app, args(requestId='other'), {'sessionId': 'session'})
    with pytest.raises(ValueError, match='another intent'):
        await setup.request(app, args(backend='incus'), {'sessionId': 'session'})
    release.set()
    result = await settle(app)
    assert result['state'] == 'completed'
    assert result['proof']['probeRemoved']
    app.smart_tools.install.assert_awaited_once_with({'repository': owner.REPOSITORY, 'ref': 'main', 'path': '.', 'extras': []})
    config = app.data_dir / 'test-environments.json'
    assert config.stat().st_mode & 0o777 == 0o600
    assert json.loads(config.read_text())['commit'] == owner.DTU_COMMIT
    assert app.smart_tools.state['installations'] == [previous]


async def test_revoke_before_external_effect_never_installs(app, monkeypatch):
    calls = 0
    async def guard():
        nonlocal calls
        calls += 1
        if calls == 2:
            raise ValueError('Permission was revoked')
    await setup.request(app, args(), {'sessionId': 'session'}, guard)
    result = await settle(app)
    assert result['state'] == 'failed'
    app.smart_tools.install.assert_not_called()
    assert not (app.data_dir / 'test-environments.json').exists()


async def test_omitted_backend_is_docker_and_duplicate_keeps_same_intent(app, monkeypatch):
    async def backend(base, selected, owned, record, step):
        assert base['backend'] == 'docker'
        return {**base, 'dockerHost': selected['dockerHost']}, {'probeRemoved': True}
    monkeypatch.setattr(setup, 'setup_docker', backend)
    request = {key: value for key, value in args().items() if key != 'backend'}
    await setup.request(app, request, {'sessionId': 'session'})
    result = await settle(app)
    assert result['state'] == 'completed' and result['backend'] == 'docker'
    assert result['intent'] == args()
    assert (await setup.request(app, args(), {'sessionId': 'session'}))['duplicate']
    app.smart_tools.install.assert_awaited_once()


async def test_default_never_replaces_existing_incus_binding(app, monkeypatch):
    existing = {'backend': 'incus', 'installationId': 'old', 'incus': {'project': 'retained'}}
    monkeypatch.setattr(owner, 'configuration', lambda _: (existing, 'ready', 'Existing Incus'))
    request = {key: value for key, value in args().items() if key != 'backend'}
    await setup.request(app, request, {'sessionId': 'session'})
    result = await settle(app)
    assert result['state'] == 'failed'
    assert 'does not silently replace' in result['detail']
    app.smart_tools.install.assert_not_called()
    assert existing == {'backend': 'incus', 'installationId': 'old', 'incus': {'project': 'retained'}}


async def test_unknown_side_effect_never_replays_and_blocks_new_intent(app, monkeypatch):
    calls = []
    async def backend(*values):
        await values[-1]('checking_profile', 'Checking')
        calls.append('attempted')
        raise TimeoutError('The check outcome is unknown')
    monkeypatch.setattr(setup, 'setup_docker', backend)
    await setup.request(app, args(), {'sessionId': 'session'})
    result = await settle(app)
    assert result['state'] == 'outcome_unknown'
    duplicate = await setup.request(app, args(), {'sessionId': 'session'})
    assert duplicate['operation']['state'] == 'outcome_unknown'
    with pytest.raises(ValueError, match='uncertain result'):
        await setup.request(app, args(requestId='new'), {'sessionId': 'session'})
    assert calls == ['attempted']
    assert not (app.data_dir / 'test-environments.json').exists()


async def test_current_configuration_change_is_not_overwritten(app, monkeypatch):
    async def backend(base, selected, owned, record, step):
        setup.write_json(app.data_dir / 'test-environments.json', {'enabled': False})
        return base, {'probeRemoved': True}
    monkeypatch.setattr(setup, 'setup_docker', backend)
    await setup.request(app, args(), {'sessionId': 'session'})
    result = await settle(app)
    assert result['state'] == 'outcome_unknown'
    assert json.loads((app.data_dir / 'test-environments.json').read_text()) == {'enabled': False}


async def test_already_saved_exact_probe_can_reconcile_without_effects(app, monkeypatch):
    folder = setup.root(app)
    identity = '1234'
    # Construct a completed-publication / interrupted-receipt boundary.
    intent = args()
    import hashlib
    identity = hashlib.sha256(json.dumps([intent['sessionId'], intent['requestId']], separators=(',', ':')).encode()).hexdigest()[:32]
    config = {'enabled': True, 'backend': 'docker'}
    record = {'id': identity, 'intent': intent, 'actor': {}, 'backend': 'docker', 'state': 'outcome_unknown', 'candidateConfiguration': config, 'proof': {'probeRemoved': True}}
    setup.write_json(folder / (identity + '.json'), record)
    setup.write_json(app.data_dir / 'test-environments.json', config)
    monkeypatch.setattr(setup, 'readiness', AsyncMock(return_value={'status': 'ready'}))
    result = await setup.request(app, intent, {})
    assert result['operation']['state'] == 'completed' and result['duplicate']
    app.smart_tools.install.assert_not_called()


async def test_readiness_cache_expires_and_rechecks_exact_config(app, monkeypatch):
    config = {'enabled': True, 'backend': 'docker'}
    setup.write_json(app.data_dir / 'test-environments.json', config)
    monkeypatch.setattr(owner, 'configuration', lambda _: (config, 'ready', 'Configured'))
    calls = []
    monkeypatch.setattr(owner, 'invoke', lambda *a: calls.append(a) or {'ok': True, 'capacity': {'blockers': []}})
    setup.retain_verification(app, config, {'probeRemoved': True})
    first = await setup.readiness(app)
    assert first['status'] == 'ready' and first['observedAt']
    assert await setup.readiness(app) == first
    assert len(calls) == 1
    app._test_setup_readiness['at'] -= 31
    await setup.readiness(app)
    assert len(calls) == 2
    setup.write_json(app.data_dir / 'test-environments.json', {**config, 'new': True})
    await setup.readiness(app)
    assert len(calls) == 3
    await setup.readiness(app, force=True)
    assert len(calls) == 4


async def test_platform_limit_never_installs(app, monkeypatch):
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    with pytest.raises(ValueError, match='qualified on Linux'):
        await setup.request(app, args(), {})
    app.smart_tools.install.assert_not_called()


@pytest.mark.parametrize('kind', ['symlink', 'world-readable', 'hardlink'])
def test_private_config_publication_preserves_unsafe_existing_file(app, kind):
    target = app.data_dir / 'record.json'
    other = app.data_dir / 'other.json'
    other.write_text('{}')
    other.chmod(0o600)
    if kind == 'symlink':
        target.symlink_to(other)
    elif kind == 'hardlink':
        os.link(other, target)
    else:
        target.write_text('{}')
        target.chmod(0o644)
    with pytest.raises((ValueError, OSError)):
        setup.write_json(target, {'changed': True})
    assert other.read_text() == '{}'


async def test_docker_setup_observes_daemon_without_certification_guest(app, monkeypatch, tmp_path):
    calls = []
    def run(argv, **kwargs):
        calls.append(argv)
        if 'run' in argv:
            return '{"python":"3.13.0","offline":true}'
        if 'info' in argv:
            return '{"ID":"daemon"}'
        return ''
    monkeypatch.setattr(setup, 'command', run)
    phases = []
    async def step(phase, detail):
        phases.append(phase)
    selected = {'executable': '/usr/bin/docker', 'dockerHost': 'unix:///run/docker.sock'}
    config, proof = await setup.setup_docker({'backend': 'docker'}, selected, tmp_path, {'id': 'f' * 32}, step)
    assert not any('run' in row or 'pull' in row for row in calls)
    assert config['image'] == owner.APPROVED_IMAGE and proof['configurationReady']
    assert 'probeRemoved' not in proof and not (tmp_path / 'probe.json').exists()
    assert not phases


async def test_interrupted_setup_cleanup_is_owned_and_retains_image(app, monkeypatch):
    folder = setup.root(app)
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    row = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': 'outcome_unknown'}
    setup.write_json(folder / (identity + '.json'), row)
    setup.write_json(folder / 'latest.json', {'id': identity})
    observations = [
        {'backend': 'docker', 'absent': False, 'prefix': ['docker', '--host', 'unix:///owned.sock'], 'probe': {'name': 'owned-probe'}},
        {'backend': 'docker', 'absent': True},
    ]
    monkeypatch.setattr(setup, 'observe_partial', lambda *a: observations.pop(0))
    calls = []
    monkeypatch.setattr(setup, 'command', lambda command, **kwargs: calls.append(command) or '')
    await setup.cleanup(app, args(), {})
    result = await settle(app)
    assert result['state'] == 'recovered' and result['originalState'] == 'outcome_unknown'
    assert result['cleanup']['resourcesAbsent']
    assert [call[-2:] for call in calls] == [['stop', 'owned-probe'], ['rm', 'owned-probe']]
    duplicate = await setup.cleanup(app, args(), {})
    assert duplicate['duplicate'] and len(calls) == 2


async def test_cleanup_refuses_selected_ready_runner(app):
    folder = setup.root(app)
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    row = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': 'completed'}
    setup.write_json(folder / (identity + '.json'), row)
    with pytest.raises(ValueError, match='ready runner'):
        await setup.cleanup(app, args(), {})


async def test_reconcile_absent_partial_setup_does_not_repeat_install(app, monkeypatch):
    folder = setup.root(app)
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    row = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': 'outcome_unknown'}
    setup.write_json(folder / (identity + '.json'), row)
    monkeypatch.setattr(setup, 'observe_partial', lambda *a: {'absent': True})
    result = await setup.reconcile(app, args(), {})
    assert result['operation']['state'] == 'recovered'
    app.smart_tools.install.assert_not_called()


def test_capacity_defaults_use_host_memory_conservatively(monkeypatch):
    for gib, slots in [(8, 1), (16, 2), (128, 2)]:
        monkeypatch.setattr(setup.os, 'sysconf', lambda key: 4096 if key == 'SC_PAGE_SIZE' else gib * 1024 ** 3 // 4096)
        policy = setup.capacity_defaults()
        assert policy['maxRunning'] == slots
        assert policy['maxInstances'] == slots + 2
        assert policy['minFreeBytes'] == 4 * 1024 ** 3


def test_verified_native_setup_relies_on_resource_admission_not_fixed_counts():
    assert setup.capacity_defaults(resource_admission=True) == {
        'maxRunning': 0, 'maxInstances': 0, 'minFreeBytes': 4 * 1024**3}


async def test_shutdown_holds_setup_ownership_until_inflight_thread_settles(app, monkeypatch):
    import threading
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    def slow_effect():
        loop.call_soon_threadsafe(entered.set)
        release.wait(5)
    async def backend(base, selected, owned, record, step):
        await step('checking_profile', 'Checking')
        await setup.settled_thread(slow_effect)
        return base, {'probeRemoved': True}
    monkeypatch.setattr(setup, 'setup_docker', backend)
    await setup.request(app, args(), {})
    await entered.wait()
    closing = asyncio.create_task(setup.close(app))
    await asyncio.sleep(0)
    assert not closing.done()
    with pytest.raises(ValueError, match='already in progress'):
        await setup.request(app, args(requestId='new'), {})
    release.set()
    await closing
    result = setup.read_json(setup.root(app) / (setup.read_json(setup.root(app) / 'latest.json')['id'] + '.json'))
    assert result['state'] == 'outcome_unknown'


async def test_existing_docker_needs_no_certification_or_configuration_rewrite(app, monkeypatch):
    config = {'enabled': True, 'backend': 'docker'}
    setup.write_json(app.data_dir / 'test-environments.json', config)
    monkeypatch.setattr(owner, 'configuration', lambda _: (config, 'ready', 'Configured'))
    monkeypatch.setattr(owner, 'invoke', lambda *a: {'ok': True, 'capacity': {'blockers': []}})
    before = await setup.readiness(app)
    assert before['status'] == 'ready' and before['backendReachable']
    verify = AsyncMock(return_value={'probeRemoved': True, 'offline': True})
    monkeypatch.setattr(setup, 'verify_existing', verify)
    await setup.request(app, args(), {})
    result = await settle(app)
    assert result['state'] == 'completed'
    verify.assert_not_called()
    app.smart_tools.install.assert_not_called()
    assert setup.read_json(app.data_dir / 'test-environments.json') == config
    assert (await setup.readiness(app))['status'] == 'ready'


def test_unknown_probe_admission_is_not_settled_by_absence(app, monkeypatch):
    record = {'id': 'a' * 32, 'backend': 'docker'}
    folder = setup.root(app) / record['id']
    folder.mkdir(mode=0o700)
    setup.write_json(folder / 'probe.json', {'name': 'owned', 'dockerHost': 'unix:///owned.sock', 'daemon': 'original'})
    setup.write_json(folder / 'effect-docker-probe.json', {'kind': 'probe', 'state': 'outcome_unknown'})
    monkeypatch.setattr(setup, 'executable', lambda _: '/usr/bin/docker')
    monkeypatch.setattr(setup, 'command', lambda argv, **kw: '{"ID":"original"}' if 'info' in argv else '')
    with pytest.raises(ValueError, match='Absence alone'):
        setup.observe_partial(app, record)
    # Explicit cleanup may close absence only after this exact owned probe was
    # physically observed and then removed, not from an empty inventory alone.
    record['cleanup'] = {'observedResources': ['probe']}
    assert setup.observe_partial(app, record)['absent']


@pytest.mark.parametrize('installed_version', ['0.4.3', '0.4.2', '0.4.1'])
async def test_incus_setup_uses_exact_remote_image_and_supported_query_scope(app, monkeypatch, tmp_path, installed_version):
    from amplifier_web import incus_environment_worker as worker
    fingerprint, daemon = 'a' * 64, 'b' * 64
    calls = []
    monkeypatch.setattr(setup.shutil, 'which', lambda _: '/usr/bin/uv')
    monkeypatch.setattr(worker, 'package_digest', lambda _: worker.QUALIFIED_PACKAGES['0.4.3'])
    monkeypatch.setattr(worker, 'file_digest', lambda *a: ('c' * 64, 10))
    monkeypatch.setattr(worker, 'host_target', lambda *a: {'supported': True, 'machineId': 'fixture'})
    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0] == '/usr/bin/uv':
            return ''
        if '-I' in argv:
            return json.dumps({'directory': '/approved/package', 'version': installed_version})
        if 'query' in argv:
            assert '--project' not in argv, 'Incus query rejects the global project flag'
            if '/1.0/instances/' in argv[-1]:
                assert '?project=unified-' in argv[-1]
                return '{"expanded_devices":{}}'
            return json.dumps({'environment': {'certificate_fingerprint': daemon, 'architectures': ['aarch64']}})
        if any(value.startswith('unified-images:') for value in argv):
            assert '--force-local' not in argv, 'Force-local discards private image remotes'
            if 'list' in argv:
                return json.dumps([{'fingerprint': fingerprint, 'type': 'container', 'architecture': 'aarch64'}, {'fingerprint': 'd' * 64, 'type': 'virtual-machine', 'architecture': 'aarch64'}])
            assert 'unified-images:' + fingerprint in argv and 'local:' in argv
            return ''
        if 'image' in argv and 'list' in argv:
            return json.dumps([{'fingerprint': fingerprint, 'cached': False, 'auto_update': False}])
        if 'storage' in argv:
            return '[{"name":"existing-pool","status":"Created"}]'
        if 'exec' in argv:
            return '{"python":"3.12.3"}'
        if 'list' in argv:
            return '[]'
        return ''
    monkeypatch.setattr(setup, 'command', run)
    record = {'id': 'f' * 32}
    async def step(phase, detail):
        record.update(phase=phase, detail=detail)
    if installed_version != '0.4.3':
        with pytest.raises(ValueError, match='approved package'):
            await setup.setup_incus({'backend': 'incus'}, {'executable': '/usr/bin/incus'}, tmp_path, record, step)
        assert not any(call[0] == '/usr/bin/incus' for call in calls)
        return
    config, proof = await setup.setup_incus({'backend': 'incus'}, {'executable': '/usr/bin/incus'}, tmp_path, record, step)
    assert config['incus']['image'] == fingerprint
    assert config['incus']['maxRunning'] == config['incus']['maxInstances'] == 0
    assert config['incus']['packageSha256'] == worker.QUALIFIED_PACKAGES['0.4.3']
    install = next(call for call in calls if 'install' in call)
    assert install[-1] == 'git+' + setup.LEGACY_REPOSITORY + '@' + setup.LEGACY_COMMIT
    assert config['incus']['preparationStorage'] == 'existing-pool'
    assert proof['probeRemoved'] and proof['offline']
    assert len([call for call in calls if 'copy' in call]) == 1
    profile = next(call for call in calls if 'profile' in call and 'device' in call)
    assert profile[profile.index('--project') + 1] == 'unified-' + record['id'][:20]
    assert profile[-2:] == ['path=/', 'pool=existing-pool']


async def test_explicit_same_setup_can_publish_verified_candidate_without_replay(app, monkeypatch):
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    candidate = {'enabled': True, 'backend': 'docker'}
    record = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': 'outcome_unknown',
              'priorConfiguration': None, 'candidateConfiguration': candidate, 'proof': {'probeRemoved': True, 'daemon': 'original'}}
    setup.write_json(setup.root(app) / (identity + '.json'), record)
    monkeypatch.setattr(owner, 'invoke', lambda *a: {'ok': True, 'capacity': {'scope': {'daemon': 'original'}, 'blockers': []}})
    result = await setup.request(app, args(), {})
    assert result['operation']['state'] == 'completed'
    assert setup.read_json(app.data_dir / 'test-environments.json') == candidate
    app.smart_tools.install.assert_not_called()


async def test_retained_setup_handles_capacity_denial_without_publishing(app, monkeypatch):
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    candidate = {'enabled': True, 'backend': 'docker'}
    record = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': 'outcome_unknown',
              'priorConfiguration': None, 'candidateConfiguration': candidate, 'proof': {'probeRemoved': True, 'daemon': 'original'}}
    setup.write_json(setup.root(app) / (identity + '.json'), record)
    monkeypatch.setattr(owner, 'invoke', lambda *a: {'ok': False, 'capacity': None, 'code': 'storage_unknown'})
    with pytest.raises(ValueError, match='backend identity could not be confirmed'):
        await setup.request(app, args(), {})
    assert not (app.data_dir / 'test-environments.json').exists()
    app.smart_tools.install.assert_not_called()


@pytest.mark.parametrize('state', ['recovered', 'outcome_unknown'])
async def test_cleaned_setup_cannot_republish_retained_candidate(app, monkeypatch, state):
    import hashlib
    identity = hashlib.sha256(json.dumps(['session', 'setup'], separators=(',', ':')).encode()).hexdigest()[:32]
    candidate = {'enabled': True, 'backend': 'docker'}
    record = {'id': identity, 'intent': args(), 'actor': {}, 'backend': 'docker', 'state': state, 'cleanup': {'state': 'failed'},
              'priorConfiguration': None, 'candidateConfiguration': candidate, 'proof': {'probeRemoved': True}}
    setup.write_json(setup.root(app) / (identity + '.json'), record)
    complete = AsyncMock()
    monkeypatch.setattr(setup, 'complete_retained', complete)
    result = await setup.request(app, args(), {})
    assert result['operation']['state'] == state
    complete.assert_not_awaited()
    assert not (app.data_dir / 'test-environments.json').exists()


def test_completion_capability_excludes_cleaned_or_unproven_setup():
    record = {'intent': args(), 'state': 'outcome_unknown', 'candidateConfiguration': {'enabled': True}, 'proof': {'probeRemoved': True}}
    assert setup.public(record)['canComplete']
    record['cleanup'] = {'state': 'completed'}
    assert not setup.public(record)['canComplete']
    del record['cleanup']
    record['proof']['probeRemoved'] = False
    assert not setup.public(record)['canComplete']


@pytest.fixture
def sandbox_app(app, monkeypatch):
    if os.name != 'posix':
        pytest.skip('Sandbox setup records are POSIX-only; native Windows setup is explicitly unsupported.')
    from amplifier_web import sandbox_environments as sandbox
    app.lock = asyncio.Lock()
    app.configuration_authority = SimpleNamespace(check=lambda authority: None)
    monkeypatch.setattr(sandbox.metadata, 'version', lambda _: '0.21.1')
    return app


def sandbox_inspection(app):
    folder = app.data_dir / 'prepared-sandbox'
    folder.mkdir(mode=0o700, exist_ok=True)
    return {'ok': True, 'stateRoot': str(folder), 'guestReady': False, 'engines': [],
            'reason': 'Choose a prepared image.', 'choices': [{'id': 'ubuntu-r2', 'baselineId': 'ubuntu',
            'baselineRevision': 2, 'label': 'Ubuntu 24.04 ARM64', 'token': 'a'*64, 'available': True, 'reasons': []}]}


async def sandbox_run(app, action, **extra):
    current = setup.sandbox_snapshot(app)
    result = await setup.sandbox_dispatch(app, 'testing.sandbox.' + action,
        {'requestId': action, 'expectedRevision': current['revision'], **extra}, None)
    await asyncio.gather(*list(app._test_setup_tasks.values()))
    return result, setup.sandbox_snapshot(app)


async def test_sandbox_settings_open_is_passive_and_independent_of_old_setup(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'check_setup', lambda _: pytest.fail('Passive read probed Sandbox'))
    result = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.read', {}, None)
    assert result['result']['package']['compatible'] and result['result']['operation'] is None
    assert not (sandbox_app.data_dir / 'test-runner-setup').exists()
    folder = setup.root(sandbox_app)
    setup.write_json(folder / 'latest.json', {'id': 'old-docker'})
    setup.write_json(folder / 'old-docker.json', {'state': 'outcome_unknown'})
    assert setup.sandbox_snapshot(sandbox_app)['operation'] is None
    sandbox_app.smart_tools.install.assert_not_called()


async def test_sandbox_explicit_check_then_exact_selection_and_no_replay(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    inspection = sandbox_inspection(sandbox_app)
    calls = []
    def check(root):
        calls.append(root)
        return inspection
    monkeypatch.setattr(sandbox, 'check_setup', check)
    initial = setup.sandbox_snapshot(sandbox_app)
    first, checked = await sandbox_run(sandbox_app, 'check')
    assert first['result']['operation']['state'] == 'accepted'
    assert checked['inspection'] == inspection and calls == [None]
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()
    duplicate = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check',
        {'requestId': 'check', 'expectedRevision': initial['revision']}, None)
    assert duplicate['duplicate'] and len(calls) == 1
    _, chosen = await sandbox_run(sandbox_app, 'select', inspectionId=checked['operation']['id'], candidateId='ubuntu-r2')
    assert chosen['operation']['state'] == 'completed'
    selected = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert selected['sandbox']['baselineRevision'] == 2 and selected['sandbox']['profile'] == 'automation'
    assert selected['sandbox']['network'] == 'none' and selected['sandbox']['retention'] == 'persistent'
    assert selected['sandboxPackage'] == {'name': 'sandbox-computer', 'apiVersion': '0.21'}
    assert calls == [None, inspection['stateRoot']]
    sandbox_app.smart_tools.install.assert_not_called()


@pytest.mark.parametrize('change', ['token', 'unavailable', 'configuration'])
async def test_sandbox_selection_rechecks_identity_prerequisites_and_configuration(sandbox_app, monkeypatch, change):
    from copy import deepcopy
    from amplifier_web import sandbox_environments as sandbox
    inspection = sandbox_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', lambda _: deepcopy(inspection))
    _, checked = await sandbox_run(sandbox_app, 'check')
    if change == 'token':
        inspection['choices'][0]['token'] = 'b'*64
    elif change == 'unavailable':
        inspection['choices'][0]['available'] = False
    else:
        def check(_):
            setup.write_json(sandbox_app.data_dir / 'test-environments.json', {'backend': 'incus', 'retained': True})
            return deepcopy(inspection)
        monkeypatch.setattr(sandbox, 'check_setup', check)
    _, result = await sandbox_run(sandbox_app, 'select', inspectionId=checked['operation']['id'], candidateId='ubuntu-r2')
    assert result['operation']['state'] == 'failed'
    raw = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert raw == ({'backend': 'incus', 'retained': True} if change == 'configuration' else None)


async def test_sandbox_lost_probe_result_is_retained_not_replayed(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    calls = []
    def lost(_):
        calls.append('check')
        raise RuntimeError('Result not confirmed')
    monkeypatch.setattr(sandbox, 'check_setup', lost)
    before = setup.sandbox_snapshot(sandbox_app)
    _, result = await sandbox_run(sandbox_app, 'check')
    assert result['operation']['state'] == 'outcome_unknown' and result['inspection'] is None
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', {'requestId': 'check', 'expectedRevision': before['revision']}, None)
    assert calls == ['check'] and not (sandbox_app.data_dir / 'test-environments.json').exists()


async def test_sandbox_selection_rechecks_authority_after_probe(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    inspection = sandbox_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', lambda _: inspection)
    _, checked = await sandbox_run(sandbox_app, 'check')
    def refused(_):
        raise ValueError('Authority revoked')
    def check(_):
        sandbox_app.configuration_authority.check = refused
        return inspection
    monkeypatch.setattr(sandbox, 'check_setup', check)
    _, result = await sandbox_run(sandbox_app, 'select', inspectionId=checked['operation']['id'], candidateId='ubuntu-r2')
    assert result['operation']['state'] == 'failed' and not (sandbox_app.data_dir / 'test-environments.json').exists()


async def test_sandbox_check_owns_existing_setup_lock_until_original_probe_settles(sandbox_app, monkeypatch):
    import threading
    from amplifier_web import sandbox_environments as sandbox
    from amplifier_web.errors import AppError
    entered, release = threading.Event(), threading.Event()
    def check(_):
        entered.set()
        assert release.wait(5)
        return sandbox_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', check)
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'one', 'expectedRevision': before['revision']}
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', args, None)
    try:
        await asyncio.to_thread(entered.wait, 5)
        assert setup.sandbox_snapshot(sandbox_app)['operation']['state'] == 'running'
        duplicate = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', args, None)
        assert duplicate['duplicate']
        with pytest.raises(AppError, match='already working'):
            await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', {**args, 'requestId': 'two'}, None)
    finally:
        release.set()
        await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    assert setup.sandbox_snapshot(sandbox_app)['operation']['state'] == 'completed'


async def test_sandbox_result_write_failure_releases_lock_and_keeps_original_unknown(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'check_setup', lambda _: sandbox_inspection(sandbox_app))
    write = setup.write_json
    def failed_result(path, value):
        if value.get('state') == 'completed':
            raise OSError('Simulated result write failure')
        return write(path, value)
    monkeypatch.setattr(setup, 'write_json', failed_result)
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'lost-write', 'expectedRevision': before['revision']}
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', args, None)
    results = await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()), return_exceptions=True)
    assert len(results) == 1 and isinstance(results[0], OSError)
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['state'] == 'outcome_unknown' and current['inspection'] is None
    with setup.FileLock(str(setup.root(sandbox_app) / 'setup.lock'), timeout=0):
        pass
    duplicate = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check', args, None)
    assert duplicate['duplicate'] and duplicate['result']['operation']['state'] == 'outcome_unknown'


def source_inspection(app):
    value = sandbox_inspection(app)
    return {'ok': True, 'stateRoot': value['stateRoot'], 'source': {
        'preset': 'ubuntu-command', 'stage': 'imported-unobserved',
        'baselineId': 'ubuntu', 'baselineRevision': 2}}


def sandbox_setup_inspection(app):
    return {**sandbox_inspection(app), 'stateIdentity': {
        'rootDevice': 1, 'rootInode': 2, 'registryDevice': 1, 'registryInode': 3}}


async def test_sandbox_setup_reuses_available_image_without_changing_defaults(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    original = {'backend': 'incus', 'enabled': True, 'preserve': 'original'}
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', original)
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    calls = []
    def check(folder, **kwargs):
        calls.append((folder, kwargs))
        return sandbox_setup_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', check)
    first, value = await sandbox_run(sandbox_app, 'setup')
    assert value['operation']['state'] == 'completed' and value['inspection']['guestReady'] is False
    assert len(calls) == 1 and calls[0][1]['engine_reference']['sandboxEnginePrefix'] == '/original/runtime/sandbox'
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == original
    # 1-click setup auto-selects the prepared image as a coexisting Sandbox without touching the Incus primary.
    assert value['selectedBackend'] == 'incus'
    assert value['selected']['baselineId'] == 'ubuntu' and value['selected']['baselineRevision'] == 2
    coexisting = setup.read_json(sandbox_app.data_dir / 'sandbox-environment.json')
    assert coexisting['enabled'] is True and coexisting['backend'] == 'sandbox'
    sandbox_app.smart_tools.install.assert_not_called()


async def test_sandbox_setup_records_source_and_engine_before_import_then_refreshes_chooser(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    inspection = sandbox_setup_inspection(sandbox_app)
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append(action)
        if action == 'setup-prepare':
            record = setup.read_json(setup.root(sandbox_app) / (setup.read_json(setup.root(sandbox_app) / 'sandbox-latest.json')['id'] + '.json'))
            assert record['phase'] == 'preparing-source'
            assert record['sourceOperationId'] == kwargs['source_operation']
            assert record['stateRoot'] == folder == inspection['stateRoot']
            assert record['sandboxEnginePrefix'] == '/original/runtime/sandbox'
            return source_inspection(sandbox_app)
        return {**inspection, 'choices': []} if len(calls) == 1 else inspection
    monkeypatch.setattr(sandbox, 'check_setup', check)
    before = setup.sandbox_snapshot(sandbox_app)
    _, current = await sandbox_run(sandbox_app, 'setup')
    assert calls == ['setup-check', 'setup-prepare', 'setup-check']
    assert current['inspection']['prepared'] == source_inspection(sandbox_app)['source']
    assert current['inspection']['choices'][0]['available'] and current['operation']['state'] == 'completed'
    # 1-click setup automatically selects and saves the prepared Ubuntu baseline.
    assert current['selected']['baselineId'] == 'ubuntu' and current['selected']['baselineRevision'] == 2
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['enabled'] is True and saved['backend'] == 'sandbox'
    assert saved['sandbox']['baselineId'] == 'ubuntu' and saved['sandbox']['baselineRevision'] == 2
    duplicate = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', {
        'requestId': 'setup', 'expectedRevision': before['revision']}, None)
    assert duplicate['duplicate'] and len(calls) == 3


async def test_sandbox_setup_missing_prerequisite_is_confirmed_before_import(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    calls = []
    def check(folder, **kwargs):
        calls.append(kwargs.get('action', 'setup-check'))
        inspection = sandbox_setup_inspection(sandbox_app)
        return ({'ok': True, 'stateRoot': folder, 'source': {'stage': 'blocked',
                 'reason': 'Ubuntu setup needs: access to /dev/kvm', 'missingPrerequisites': ['access to /dev/kvm']}}
                if kwargs.get('action') else {**inspection, 'choices': []})
    monkeypatch.setattr(sandbox, 'check_setup', check)
    _, current = await sandbox_run(sandbox_app, 'setup')
    assert current['operation']['state'] == 'failed'
    assert current['operation']['detail'] == 'Ubuntu setup needs: access to /dev/kvm'
    assert not current['operation']['canContinue'] and calls == ['setup-check', 'setup-prepare']
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()


async def test_sandbox_same_setup_recovers_original_import_without_current_prefix_or_config_mutation(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    from amplifier_web.errors import AppError
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    inspection = sandbox_setup_inspection(sandbox_app)
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append(action)
        assert kwargs['engine_reference']['sandboxEnginePrefix'] == '/original/runtime/sandbox'
        if action == 'setup-prepare':
            raise RuntimeError('Original import response lost')
        if action == 'setup-recover':
            assert folder == inspection['stateRoot']
            return source_inspection(sandbox_app)
        return {**inspection, 'choices': []} if len(calls) == 1 else inspection
    monkeypatch.setattr(sandbox, 'check_setup', check)
    _, lost = await sandbox_run(sandbox_app, 'setup')
    original = lost['operation']
    assert original['state'] == 'outcome_unknown' and original['canContinue']
    for action in ('setup', 'check'):
        with pytest.raises(AppError, match='Continue the original'):
            await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.' + action,
                {'requestId': 'new-' + action, 'expectedRevision': lost['revision']}, None)
    with pytest.raises(AppError, match='different choices'):
        await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
            {**original['request'], 'stateRoot': '/different'}, None)
    selected = {'backend': 'docker', 'enabled': False, 'preserved': True}
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', selected)
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: pytest.fail('Recovery reselected engines'))
    resumed = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', original['request'], None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    completed = setup.sandbox_snapshot(sandbox_app)
    assert resumed['accepted'] and completed['operation']['id'] == original['id']
    assert completed['operation']['state'] == 'completed'
    assert calls == ['setup-check', 'setup-prepare', 'setup-recover', 'setup-check']
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == selected


@pytest.mark.parametrize('interrupted_state', ['accepted', 'running', 'outcome_unknown'])
@pytest.mark.parametrize('phase', ['preparing-source', 'checking-source', 'checking-image'])
async def test_sandbox_orphaned_setup_observes_same_source_only(sandbox_app, monkeypatch, interrupted_state, phase):
    import hashlib
    from amplifier_web import sandbox_environments as sandbox
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'orphaned', 'expectedRevision': before['revision']}
    identity = hashlib.sha256(('sandbox-settings:' + args['requestId']).encode()).hexdigest()[:32]
    record = {'id': identity, 'intent': {'action': 'testing.sandbox.setup', **args},
        'state': interrupted_state, 'detail': 'Interrupted', 'updatedAt': 1, 'phase': phase,
        'stateRoot': sandbox_setup_inspection(sandbox_app)['stateRoot'], 'sandboxEnginePrefix': None,
        'sourceOperationId': 'amplifier-setup-' + identity, 'priorConfiguration': None,
        'sourceStateIdentity': sandbox_setup_inspection(sandbox_app)['stateIdentity']}
    setup.write_json(setup.root(sandbox_app) / (identity + '.json'), record)
    setup.write_json(setup.root(sandbox_app) / 'sandbox-latest.json', {'id': identity})
    calls = []
    def check(folder, **kwargs):
        calls.append(kwargs.get('action', 'setup-check'))
        assert kwargs['engine_reference']['sandboxEnginePrefix'] is None
        if kwargs.get('action') == 'setup-recover':
            raise RuntimeError('Original source receipt is missing or ambiguous')
        pytest.fail('Import or fresh check replayed')
    monkeypatch.setattr(sandbox, 'check_setup', check)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', args, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    assert calls == ['setup-recover']
    assert setup.sandbox_snapshot(sandbox_app)['operation']['state'] == 'outcome_unknown'


async def test_sandbox_setup_rechecks_authority_before_image_preparation(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    calls = []
    def denied(_):
        raise ValueError('Authority revoked')
    def check(folder, **kwargs):
        calls.append(kwargs.get('action', 'setup-check'))
        sandbox_app.configuration_authority.check = denied
        return {**sandbox_setup_inspection(sandbox_app), 'choices': []}
    monkeypatch.setattr(sandbox, 'check_setup', check)
    _, current = await sandbox_run(sandbox_app, 'setup')
    assert calls == ['setup-check'] and current['operation']['state'] == 'failed'
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()


async def test_sandbox_source_import_keeps_setup_lock_until_cancelled_thread_settles(sandbox_app, monkeypatch):
    import threading
    from amplifier_web import sandbox_environments as sandbox
    from amplifier_web.errors import AppError
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    entered, release = threading.Event(), threading.Event()
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append(action)
        if action == 'setup-prepare':
            entered.set()
            assert release.wait(5)
            return source_inspection(sandbox_app)
        return {**sandbox_setup_inspection(sandbox_app), 'choices': []}
    monkeypatch.setattr(sandbox, 'check_setup', check)
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'importing', 'expectedRevision': before['revision']}
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', args, None)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        closing = asyncio.create_task(setup.close(sandbox_app))
        await asyncio.sleep(0)
        with pytest.raises(AppError, match='already working'):
            await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', {**args, 'requestId': 'new'}, None)
        assert not closing.done()
    finally:
        release.set()
    await closing
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['state'] == 'outcome_unknown' and current['operation']['canContinue']
    assert calls == ['setup-check', 'setup-prepare']
    with setup.FileLock(str(setup.root(sandbox_app) / 'setup.lock'), timeout=0):
        pass


async def test_sandbox_initial_check_cancellation_resumes_same_request_before_first_import(sandbox_app, monkeypatch):
    import threading
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    entered, release = threading.Event(), threading.Event()
    inspection = sandbox_setup_inspection(sandbox_app)
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append(action)
        assert kwargs['engine_reference']['sandboxEnginePrefix'] == '/original/runtime/sandbox'
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        if action == 'setup-prepare':
            record = setup.read_json(setup.root(sandbox_app) / (setup.read_json(setup.root(sandbox_app) / 'sandbox-latest.json')['id'] + '.json'))
            assert record['phase'] == 'preparing-source' and record['stateRoot'] == inspection['stateRoot']
            return source_inspection(sandbox_app)
        assert action == 'setup-check', 'No source operation exists before first import admission'
        return inspection if calls.count('setup-check') == 3 else {**inspection, 'choices': []}
    monkeypatch.setattr(sandbox, 'check_setup', check)
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'interrupted-check', 'expectedRevision': before['revision']}
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', args, None)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        closing = asyncio.create_task(setup.close(sandbox_app))
        await asyncio.sleep(0)
        assert not closing.done()
        with pytest.raises(setup.Timeout):
            with setup.FileLock(str(setup.root(sandbox_app) / 'setup.lock'), timeout=0):
                pass
    finally:
        release.set()
    await closing
    interrupted = setup.sandbox_snapshot(sandbox_app)
    record = setup.read_json(setup.root(sandbox_app) / (interrupted['operation']['id'] + '.json'))
    assert record['state'] == 'outcome_unknown' and record['phase'] == 'checking'
    assert record['stateRoot'] is None and 'sourceResult' not in record
    assert calls == ['setup-check']
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: pytest.fail('Original engine selection was replaced'))
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', interrupted['operation']['request'], None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['id'] == record['id']
    assert current['operation']['state'] == 'completed'
    assert calls == ['setup-check', 'setup-check', 'setup-prepare', 'setup-check']
    # Resumed 1-click setup auto-selects the prepared baseline when prior configuration is unchanged.
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['enabled'] is True and saved['backend'] == 'sandbox'
    assert saved['sandbox']['baselineId'] == 'ubuntu' and saved['sandbox']['baselineRevision'] == 2


async def test_sandbox_absent_before_worker_dispatch_finishes_same_operation_with_private_witness(sandbox_app, monkeypatch):
    from copy import deepcopy
    from sandbox_computer import lib as public
    from amplifier_web import sandbox_environments as sandbox, sandbox_environment_worker as worker
    from test_sandbox_environment_worker import source_library
    lib, request, plan, imported = source_library(sandbox_app.data_dir)
    lib.state_location = lambda: worker.Path(request['stateRoot'])
    inventory = lib.inventory
    ready = False
    lib.inventory = lambda **kwargs: inventory(**kwargs) if ready else {'candidates': []}
    def onboard(**kwargs):
        nonlocal ready
        lib.calls.append(('source', (), kwargs))
        if kwargs['action'] == 'status':
            return public.source_onboard(**kwargs)  # Real canonical absent-operation result.
        if kwargs['action'] == 'plan':
            return deepcopy(plan)
        assert kwargs['action'] == 'apply'
        ready = True
        return {**imported, 'operation_id': kwargs['operation_id'], 'baseline_name': kwargs['name'],
                'baseline_id': 'ubuntu', 'revision': 2}
    lib.source_onboard = onboard
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append(action)
        if action == 'setup-prepare':
            identity = setup.read_json(setup.root(sandbox_app) / 'sandbox-latest.json')['id']
            row = setup.read_json(setup.root(sandbox_app) / (identity + '.json'))
            assert row['phase'] == 'preparing-source'
            assert row['sourceStateIdentity'] == request['stateIdentity']
            raise RuntimeError('Lost worker dispatch before its first source call')
        return worker.execute_call({'action': action, 'stateRoot': folder,
            'sourceOperationId': kwargs.get('source_operation'), 'sandboxPackage': worker.included_contract(),
            'stateIdentity': kwargs.get('state_identity'), 'captureIdentity': kwargs.get('capture_identity')}, lib)
    monkeypatch.setattr(sandbox, 'check_setup', check)
    _, interrupted = await sandbox_run(sandbox_app, 'setup')
    original = interrupted['operation']
    assert original['state'] == 'outcome_unknown' and not any(call[0] == 'source' for call in lib.calls)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', original['request'], None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['state'] == 'completed' and current['operation']['id'] == original['id']
    assert calls == ['setup-check', 'setup-prepare', 'setup-recover', 'setup-check']
    sources = [call[2] for call in lib.calls if call[0] == 'source']
    assert [call['action'] for call in sources] == ['status', 'plan', 'apply']
    assert {call['operation_id'] for call in sources} == {'amplifier-setup-' + original['id']}
    assert current['inspection']['prepared']['baselineId'] == 'ubuntu'
    assert 'stateIdentity' not in json.dumps(current) and 'sourceStateIdentity' not in json.dumps(current)
    # Resumed 1-click setup auto-selects the verified baseline when no opt-out or concurrent change occurred.
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['enabled'] is True and saved['backend'] == 'sandbox'
    assert saved['sandbox']['baselineId'] == 'ubuntu' and saved['sandbox']['baselineRevision'] == 2


async def test_sandbox_setup_respects_explicit_opt_out_and_auto_select_false(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    inspection = sandbox_setup_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', lambda folder, **kwargs: inspection)

    # Explicit primary Sandbox opt-out (enabled: False) is never overwritten.
    primary_opt_out = {'enabled': False, 'backend': 'sandbox'}
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', primary_opt_out)
    _, res = await sandbox_run(sandbox_app, 'setup')
    assert res['operation']['state'] == 'completed'
    assert res['selected'] is None
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == primary_opt_out
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()

    # Explicit sibling Sandbox opt-out alongside Docker primary is never overwritten.
    docker_primary = {'enabled': True, 'backend': 'docker'}
    sibling_opt_out = {'enabled': False, 'backend': 'sandbox'}
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', docker_primary)
    setup.write_json(sandbox_app.data_dir / 'sandbox-environment.json', sibling_opt_out)
    before = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-sibling-opt-out', 'expectedRevision': before['revision']}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    after = setup.sandbox_snapshot(sandbox_app)
    assert after['operation']['state'] == 'completed' and after['selected'] is None
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == docker_primary
    assert setup.read_json(sandbox_app.data_dir / 'sandbox-environment.json') == sibling_opt_out

    # Explicit autoSelect=False skips persisting config while still completing setup.
    (sandbox_app.data_dir / 'test-environments.json').unlink()
    (sandbox_app.data_dir / 'sandbox-environment.json').unlink()
    before_false = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-no-autoselect', 'expectedRevision': before_false['revision'], 'autoSelect': False}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    after_false = setup.sandbox_snapshot(sandbox_app)
    assert after_false['operation']['state'] == 'completed' and after_false['selected'] is None
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()


async def test_sandbox_setup_preserves_existing_sandbox_and_never_replays_failed_save(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    inspection = sandbox_setup_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', lambda folder, **kwargs: inspection)

    # An already-selected Sandbox configuration is preserved rather than overwritten.
    existing = {
        'enabled': True, 'backend': 'sandbox',
        'sandboxPackage': {'name': 'sandbox-computer', 'apiVersion': '0.21'},
        'sandbox': {'stateRoot': inspection['stateRoot'], 'baselineId': 'custom', 'baselineRevision': 1,
                    'name': 'Custom', 'location': 'This computer', 'retention': 'persistent',
                    'network': 'none', 'profile': 'automation'},
    }
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', existing)
    _, current = await sandbox_run(sandbox_app, 'setup')
    assert current['operation']['state'] == 'completed'
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == existing

    # A failure while persisting config in phase='saving' stays outcome_unknown and is not replayed.
    (sandbox_app.data_dir / 'test-environments.json').unlink()
    real_write = setup.write_json
    def fail_config_save(path, value):
        if setup.Path(path).name == 'test-environments.json':
            raise OSError('Simulated config save failure')
        return real_write(path, value)
    monkeypatch.setattr(setup, 'write_json', fail_config_save)
    before = setup.sandbox_snapshot(sandbox_app)
    args = {'requestId': 'save-failed', 'expectedRevision': before['revision']}
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', args, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    failed = setup.sandbox_snapshot(sandbox_app)
    assert failed['operation']['state'] == 'outcome_unknown'
    assert failed['operation']['phase'] == 'saving'
    assert failed['operation']['canContinue'] is False
    monkeypatch.setattr(sandbox, 'check_setup', lambda *a, **k: pytest.fail('Failed save must not replay'))
    duplicate = await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', args, None)
    assert duplicate['duplicate'] is True and duplicate['result']['operation']['state'] == 'outcome_unknown'


async def test_sandbox_setup_stays_check_only_on_windows(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    folder = sandbox_app.data_dir / 'windows-sandbox'
    folder.mkdir(mode=0o700, exist_ok=True)
    win_inspection = {
        'ok': True, 'stateRoot': str(folder), 'guestReady': False, 'engines': [],
        'reason': 'Windows desktop capability checked. Choose it explicitly to enable.',
        'stateIdentity': {'rootDevice': 1, 'rootInode': 2, 'registryDevice': 1, 'registryInode': 3},
        'choices': [{
            'id': 'windows-desktop', 'label': 'Windows desktop', 'token': 'c' * 64,
            'available': True, 'reasons': [],
            'settings': {'kind': 'windows-desktop', 'memoryMb': 4096, 'retention': 'destroy',
                         'network': 'none', 'profile': 'installer', 'name': 'Windows desktop',
                         'location': 'This computer'},
        }],
    }
    monkeypatch.setattr(sandbox, 'check_setup', lambda state_root, **kwargs: win_inspection)

    # On Windows (sys.platform == 'win32'), testing.sandbox.setup is strictly check-only and never auto-selects.
    monkeypatch.setattr(setup.sys, 'platform', 'win32')
    _, current = await sandbox_run(sandbox_app, 'setup')
    assert current['operation']['state'] == 'completed'
    assert current['operation']['detail'] == win_inspection['reason']
    assert current['selected'] is None
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()

    # Even if an available non-desktop choice is present, sys.platform == 'win32' stays check-only.
    ubuntu_inspection = sandbox_setup_inspection(sandbox_app)
    monkeypatch.setattr(sandbox, 'check_setup', lambda state_root, **kwargs: ubuntu_inspection)
    before_win = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-win-platform-guard', 'expectedRevision': before_win['revision']}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    after_win = setup.sandbox_snapshot(sandbox_app)
    assert after_win['operation']['state'] == 'completed'
    assert after_win['operation']['detail'] == ubuntu_inspection['reason']
    assert after_win['selected'] is None
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()

    # Defense in depth: even with a non-Windows platform string, a windows-desktop choice is never auto-selected.
    monkeypatch.setattr(sandbox, 'check_setup', lambda state_root, **kwargs: win_inspection)
    monkeypatch.setattr(setup.sys, 'platform', 'linux')
    before = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-win-choice', 'expectedRevision': before['revision']}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    after = setup.sandbox_snapshot(sandbox_app)
    assert after['operation']['state'] == 'completed'
    assert after['operation']['detail'] == win_inspection['reason']
    assert after['selected'] is None
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()


async def test_sandbox_disabled_primary_config_preserves_custom_state_root(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: None)
    custom_root = sandbox_app.data_dir / 'custom-sandbox-root'
    custom_root.mkdir(mode=0o700, exist_ok=True)
    disabled_primary = {
        'enabled': False, 'backend': 'sandbox',
        'sandbox': {'stateRoot': str(custom_root), 'baselineId': 'ubuntu', 'baselineRevision': 1},
    }
    setup.write_json(sandbox_app.data_dir / 'test-environments.json', disabled_primary)

    snap = setup.sandbox_snapshot(sandbox_app)
    # Disabled primary Sandbox config must NOT report as selected, yet preserves its custom stateRoot default.
    assert snap['selected'] is None
    assert snap['stateRoot'] == str(custom_root)

    seen_roots = []
    inspection = {**sandbox_setup_inspection(sandbox_app), 'stateRoot': str(custom_root)}
    def check(folder, **kwargs):
        seen_roots.append(folder)
        return inspection
    monkeypatch.setattr(sandbox, 'check_setup', check)

    _, checked = await sandbox_run(sandbox_app, 'check')
    assert checked['operation']['state'] == 'completed'
    assert seen_roots == [str(custom_root)]
    assert checked['selected'] is None

    _, after_setup = await sandbox_run(sandbox_app, 'setup')
    assert after_setup['operation']['state'] == 'completed'
    assert seen_roots == [str(custom_root), str(custom_root)]
    assert after_setup['selected'] is None
    assert setup.read_json(sandbox_app.data_dir / 'test-environments.json') == disabled_primary
    assert not (sandbox_app.data_dir / 'sandbox-environment.json').exists()


def test_sandbox_setup_schema_accepts_optional_preset_and_rejects_unknown():
    import jsonschema
    definitions = setup.sandbox_definitions(
        lambda fields=None, required=None: {
            'type': 'object', 'properties': fields or {},
            'required': required or [], 'additionalProperties': False,
        },
        lambda maximum: {'type': 'string', 'maxLength': maximum})
    schema = definitions['testing.sandbox.setup'][1]
    assert schema['properties']['preset'] == {
        'type': 'string', 'enum': ['ubuntu-command', 'ubuntu-reach-dtu'], 'default': 'ubuntu-command',
    }
    base = {'requestId': 'req-1', 'expectedRevision': 'a' * 64}
    jsonschema.validate(base, schema)
    jsonschema.validate({**base, 'preset': 'ubuntu-command'}, schema)
    jsonschema.validate({**base, 'preset': 'ubuntu-reach-dtu'}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**base, 'preset': 'ubuntu-evil'}, schema)


async def test_sandbox_setup_reach_dtu_preset_prepares_despite_existing_command_baseline_and_selects_it(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    from amplifier_web.errors import AppError
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    base_inspection = sandbox_setup_inspection(sandbox_app)
    command_choice = {
        **base_inspection['choices'][0],
        'reachChannel': False, 'previewChannel': False, 'networkProxy': False,
    }
    reach_dtu_choice = {
        'id': 'ubuntu-reach-dtu-r1', 'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
        'token': 'd' * 64, 'label': 'linux 24.04 arm64', 'available': True, 'reasons': [],
        'reachChannel': True, 'previewChannel': True, 'networkProxy': True, 'provisioned': True,
    }
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append((action, kwargs.get('preset')))
        if action == 'setup-prepare':
            return {
                'ok': True, 'stateRoot': base_inspection['stateRoot'],
                'source': {
                    'preset': 'ubuntu-reach-dtu', 'stage': 'imported-unobserved',
                    'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
                },
            }
        choices = [command_choice] if len(calls) == 1 else [command_choice, reach_dtu_choice]
        return {**base_inspection, 'choices': choices}
    monkeypatch.setattr(sandbox, 'check_setup', check)

    before = setup.sandbox_snapshot(sandbox_app)
    # Invalid preset or preset on check is rejected fail-closed.
    with pytest.raises(AppError, match='supported Ubuntu setup preset'):
        await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
            {'requestId': 'bad-preset', 'expectedRevision': before['revision'], 'preset': 'bogus'}, None)
    with pytest.raises(AppError, match='only supported for Sandbox setup'):
        await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.check',
            {'requestId': 'check-preset', 'expectedRevision': before['revision'], 'preset': 'ubuntu-reach-dtu'}, None)

    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-reach-dtu', 'expectedRevision': before['revision'], 'preset': 'ubuntu-reach-dtu'}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['state'] == 'completed'
    assert calls == [
        ('setup-check', 'ubuntu-reach-dtu'),
        ('setup-prepare', 'ubuntu-reach-dtu'),
        ('setup-check', 'ubuntu-reach-dtu'),
    ]
    assert current['inspection']['prepared']['preset'] == 'ubuntu-reach-dtu'
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['enabled'] is True and saved['backend'] == 'sandbox'
    assert saved['sandbox']['baselineId'] == 'ubuntu-reach-dtu'
    assert saved['sandbox']['baselineRevision'] == 1
    # Network policy must remain fail-closed ('none') unless explicitly changed.
    assert saved['sandbox']['network'] == 'none'

    # On Windows (sys.platform == 'win32'), preset='ubuntu-reach-dtu' stays check-only and never auto-selects.
    (sandbox_app.data_dir / 'test-environments.json').unlink()
    calls.clear()
    monkeypatch.setattr(setup.sys, 'platform', 'win32')
    before_win = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-reach-dtu-win', 'expectedRevision': before_win['revision'], 'preset': 'ubuntu-reach-dtu'}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    after_win = setup.sandbox_snapshot(sandbox_app)
    assert after_win['operation']['state'] == 'completed'
    assert after_win['selected'] is None
    assert not (sandbox_app.data_dir / 'test-environments.json').exists()


async def test_sandbox_setup_reach_dtu_preset_preserved_in_recovery_request(sandbox_app, monkeypatch):
    from amplifier_web import sandbox_environments as sandbox
    from amplifier_web.errors import AppError
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    base_inspection = sandbox_setup_inspection(sandbox_app)
    command_choice = {
        **base_inspection['choices'][0],
        'reachChannel': False, 'previewChannel': False, 'networkProxy': False,
    }
    reach_dtu_choice = {
        'id': 'ubuntu-reach-dtu-r1', 'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
        'token': 'e' * 64, 'label': 'linux 24.04 arm64', 'available': True, 'reasons': [],
        'reachChannel': True, 'previewChannel': True, 'networkProxy': True, 'provisioned': True,
    }
    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append((action, kwargs.get('preset')))
        if action == 'setup-prepare':
            raise RuntimeError('Original Reach+DTU import response lost')
        if action == 'setup-recover':
            return {
                'ok': True, 'stateRoot': base_inspection['stateRoot'],
                'source': {
                    'preset': 'ubuntu-reach-dtu', 'stage': 'imported-unobserved',
                    'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
                },
            }
        choices = [command_choice] if len(calls) == 1 else [command_choice, reach_dtu_choice]
        return {**base_inspection, 'choices': choices}
    monkeypatch.setattr(sandbox, 'check_setup', check)

    before = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'recover-reach-dtu', 'expectedRevision': before['revision'], 'preset': 'ubuntu-reach-dtu'}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    lost = setup.sandbox_snapshot(sandbox_app)
    original = lost['operation']
    assert original['state'] == 'outcome_unknown' and original['canContinue'] is True
    assert original['request']['preset'] == 'ubuntu-reach-dtu'

    # Changing or omitting preset on recovery is rejected as different choices.
    with pytest.raises(AppError, match='different choices'):
        await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
            {key: value for key, value in original['request'].items() if key != 'preset'}, None)

    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup', original['request'], None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    completed = setup.sandbox_snapshot(sandbox_app)
    assert completed['operation']['state'] == 'completed'
    assert calls == [
        ('setup-check', 'ubuntu-reach-dtu'),
        ('setup-prepare', 'ubuntu-reach-dtu'),
        ('setup-recover', 'ubuntu-reach-dtu'),
        ('setup-check', 'ubuntu-reach-dtu'),
    ]
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['sandbox']['baselineId'] == 'ubuntu-reach-dtu'
    assert saved['sandbox']['network'] == 'none'


def test_sandbox_check_setup_omits_preset_by_default_and_forwards_or_rejects_preset(monkeypatch, tmp_path):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, '_included', lambda value: value)
    monkeypatch.setattr(sandbox, 'engine_environment', lambda **kwargs: {})
    sent = []
    class FakeProcess:
        returncode = 0
        def communicate(self, data):
            sent.append(json.loads(data.decode()))
            return json.dumps({'ok': True, 'stateRoot': str(tmp_path), 'choices': []}).encode(), b''
    monkeypatch.setattr(sandbox.subprocess, 'Popen', lambda *a, **k: FakeProcess())

    sandbox.check_setup(str(tmp_path))
    assert 'preset' not in sent[-1]

    sandbox.check_setup(str(tmp_path), action='setup-prepare', preset='ubuntu-reach-dtu')
    assert sent[-1]['preset'] == 'ubuntu-reach-dtu'

    with pytest.raises(ValueError, match='supported Ubuntu setup preset'):
        sandbox.check_setup(str(tmp_path), preset='ubuntu-invalid')


@pytest.mark.parametrize('incomplete_fields', [
    {'reachChannel': True, 'previewChannel': True, 'networkProxy': False, 'provisioned': True},
    {'reachChannel': True, 'previewChannel': True, 'provisioned': True},
    {'reachChannel': True, 'previewChannel': False, 'networkProxy': True, 'provisioned': True},
    {'reachChannel': False, 'previewChannel': True, 'networkProxy': True, 'provisioned': True},
    {'reachChannel': True, 'previewChannel': True, 'networkProxy': True, 'provisioned': False},
    {'reachChannel': True, 'previewChannel': True, 'networkProxy': True},
])
async def test_sandbox_setup_reach_dtu_preset_requires_reach_preview_network_proxy_and_provisioned(
    sandbox_app, monkeypatch, incomplete_fields,
):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    base_inspection = sandbox_setup_inspection(sandbox_app)
    incomplete_choice = {
        'id': 'ubuntu-partial-r1', 'baselineId': 'ubuntu-partial', 'baselineRevision': 1,
        'token': 'c' * 64, 'label': 'linux 24.04 arm64', 'available': True, 'reasons': [],
        **incomplete_fields,
    }
    complete_choice = {
        'id': 'ubuntu-reach-dtu-r1', 'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
        'token': 'd' * 64, 'label': 'linux 24.04 arm64', 'available': True, 'reasons': [],
        'reachChannel': True, 'previewChannel': True, 'networkProxy': True, 'provisioned': True,
    }
    assert setup._choice_matches_preset(incomplete_choice, 'ubuntu-reach-dtu') is False
    assert setup._choice_matches_preset(complete_choice, 'ubuntu-reach-dtu') is True

    calls = []
    def check(folder, **kwargs):
        action = kwargs.get('action', 'setup-check')
        calls.append((action, kwargs.get('preset')))
        if action == 'setup-prepare':
            return {
                'ok': True, 'stateRoot': base_inspection['stateRoot'],
                'source': {
                    'preset': 'ubuntu-reach-dtu', 'stage': 'imported-unobserved',
                    'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
                },
            }
        choices = [incomplete_choice] if len(calls) == 1 else [incomplete_choice, complete_choice]
        return {**base_inspection, 'choices': choices}
    monkeypatch.setattr(sandbox, 'check_setup', check)

    before = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'setup-require-all-flags', 'expectedRevision': before['revision'], 'preset': 'ubuntu-reach-dtu'}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    current = setup.sandbox_snapshot(sandbox_app)
    assert current['operation']['state'] == 'completed'
    assert calls == [
        ('setup-check', 'ubuntu-reach-dtu'),
        ('setup-prepare', 'ubuntu-reach-dtu'),
        ('setup-check', 'ubuntu-reach-dtu'),
    ]
    saved = setup.read_json(sandbox_app.data_dir / 'test-environments.json')
    assert saved['sandbox']['baselineId'] == 'ubuntu-reach-dtu'
    assert saved['sandbox']['baselineRevision'] == 1


def test_sandbox_snapshot_advertises_presets_on_posix_only(sandbox_app, monkeypatch):
    monkeypatch.setattr(setup.sys, 'platform', 'darwin')
    darwin_snap = setup.sandbox_snapshot(sandbox_app)
    assert darwin_snap['presets'] == ['ubuntu-command', 'ubuntu-reach-dtu']
    assert 'one-time setup VM' in darwin_snap['reason']
    assert 'Ubuntu command starts no guest' in darwin_snap['reason']

    monkeypatch.setattr(setup.sys, 'platform', 'linux')
    assert setup.sandbox_snapshot(sandbox_app)['presets'] == ['ubuntu-command', 'ubuntu-reach-dtu']

    monkeypatch.setattr(setup.sys, 'platform', 'win32')
    assert setup.sandbox_snapshot(sandbox_app)['presets'] == []


async def test_sandbox_setup_reach_dtu_progress_copy_is_truthful_while_ubuntu_command_unchanged(
    sandbox_app, monkeypatch,
):
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, 'engine_prefix', lambda home: '/original/runtime/sandbox')
    base_inspection = sandbox_setup_inspection(sandbox_app)
    reach_dtu_choice = {
        'id': 'ubuntu-reach-dtu-r1', 'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
        'token': 'd' * 64, 'label': 'linux 24.04 arm64', 'available': True, 'reasons': [],
        'reachChannel': True, 'previewChannel': True, 'networkProxy': True, 'provisioned': True,
    }
    observed_details = []
    call_count = 0

    def check_reach(folder, **kwargs):
        nonlocal call_count
        call_count += 1
        action = kwargs.get('action', 'setup-check')
        latest = setup.read_json(setup.root(sandbox_app) / 'sandbox-latest.json')
        record = setup.read_json(setup.root(sandbox_app) / (latest['id'] + '.json'))
        if action == 'setup-prepare':
            observed_details.append((record['phase'], record['detail']))
            return {
                'ok': True, 'stateRoot': base_inspection['stateRoot'],
                'source': {
                    'preset': 'ubuntu-reach-dtu', 'stage': 'imported-unobserved',
                    'baselineId': 'ubuntu-reach-dtu', 'baselineRevision': 1,
                },
            }
        if call_count == 3:
            observed_details.append((record['phase'], record['detail']))
            return {**base_inspection, 'choices': [reach_dtu_choice]}
        return {**base_inspection, 'choices': []}

    monkeypatch.setattr(sandbox, 'check_setup', check_reach)
    before = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'truthful-reach-copy', 'expectedRevision': before['revision'], 'preset': 'ubuntu-reach-dtu'}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    completed = setup.sandbox_snapshot(sandbox_app)
    assert completed['operation']['state'] == 'completed'
    assert observed_details[0][0] == 'preparing-source'
    assert 'one-time setup VM' in observed_details[0][1]
    assert 'no guest is being started' not in observed_details[0][1].lower()
    assert observed_details[1][0] == 'checking-image'
    assert 'one-time setup VM' in observed_details[1][1]
    assert 'no guest has been started' not in observed_details[1][1].lower()
    assert 'one-time setup VM' in completed['operation']['detail']
    assert 'no guest was started' not in completed['operation']['detail'].lower()

    # ubuntu-command copy remains unchanged.
    (sandbox_app.data_dir / 'test-environments.json').unlink()
    cmd_details = []
    cmd_calls = 0

    def check_cmd(folder, **kwargs):
        nonlocal cmd_calls
        cmd_calls += 1
        action = kwargs.get('action', 'setup-check')
        latest = setup.read_json(setup.root(sandbox_app) / 'sandbox-latest.json')
        record = setup.read_json(setup.root(sandbox_app) / (latest['id'] + '.json'))
        if action == 'setup-prepare':
            cmd_details.append((record['phase'], record['detail']))
            return source_inspection(sandbox_app)
        if cmd_calls == 3:
            cmd_details.append((record['phase'], record['detail']))
            return base_inspection
        return {**base_inspection, 'choices': []}

    monkeypatch.setattr(sandbox, 'check_setup', check_cmd)
    before_cmd = setup.sandbox_snapshot(sandbox_app)
    await setup.sandbox_dispatch(sandbox_app, 'testing.sandbox.setup',
        {'requestId': 'command-copy', 'expectedRevision': before_cmd['revision']}, None)
    await asyncio.gather(*list(sandbox_app._test_setup_tasks.values()))
    completed_cmd = setup.sandbox_snapshot(sandbox_app)
    assert cmd_details[0] == ('preparing-source', 'Preparing Ubuntu. This may download its verified starting image; no guest is being started.')
    assert cmd_details[1] == ('checking-image', 'Checking the prepared Ubuntu image. No guest has been started.')
    assert completed_cmd['operation']['detail'] == 'Starting image prepared and selected for future work. Existing environments keep their original connections. No guest was started.'


def test_sandbox_check_setup_maps_known_error_codes_and_falls_back_for_unknown(monkeypatch, tmp_path):
    from amplifier_web import sandbox_environment_worker as worker
    from amplifier_web import sandbox_environments as sandbox
    monkeypatch.setattr(sandbox, '_included', lambda value: value)
    monkeypatch.setattr(sandbox, 'engine_environment', lambda **kwargs: {})

    def respond(payload):
        class FakeProcess:
            returncode = 0
            def communicate(self, data):
                return json.dumps(payload).encode(), b''
        monkeypatch.setattr(sandbox.subprocess, 'Popen', lambda *a, **k: FakeProcess())

    # Known setup errorCode raises the controlled host message even if raw stderr/ANSI appeared in payload['error'].
    respond({'ok': False, 'errorCode': 'bake-cleanup-unresolved',
             'error': '\x1b[31mRAW_STDERR /private/secret\x1b[0m'})
    with pytest.raises(RuntimeError) as exc_info:
        sandbox.check_setup(str(tmp_path), action='setup-recover')
    assert str(exc_info.value) == (
        f"Sandbox setup failed (bake-cleanup-unresolved): {worker._SETUP_ERROR_MESSAGES['bake-cleanup-unresolved']}"
    )
    assert 'RAW_STDERR' not in str(exc_info.value)
    assert '/private/secret' not in str(exc_info.value)

    respond({'ok': False, 'errorCode': 'reach-dtu-bake-failed', 'error': 'ignored'})
    with pytest.raises(RuntimeError) as prep_exc:
        sandbox.check_setup(str(tmp_path), action='setup-prepare')
    assert str(prep_exc.value) == (
        f"Sandbox setup failed (reach-dtu-bake-failed): {worker._SETUP_ERROR_MESSAGES['reach-dtu-bake-failed']}"
    )

    # Unrecognized errorCode, setup-check action, and opaque sandbox_result_unconfirmed all fall back cleanly.
    respond({'ok': False, 'errorCode': 'unrecognized-internal', 'error': 'secret leak'})
    with pytest.raises(RuntimeError, match='Continue the original setup to inspect it') as unknown_exc:
        sandbox.check_setup(str(tmp_path), action='setup-recover')
    assert 'secret leak' not in str(unknown_exc.value)

    respond({'ok': False, 'errorCode': 'bake-cleanup-unresolved', 'error': 'ignored'})
    with pytest.raises(RuntimeError, match='Continue the original setup to inspect it'):
        sandbox.check_setup(str(tmp_path), action='setup-check')

    respond({'ok': False, 'status': 'unknown', 'code': 'sandbox_result_unconfirmed',
             'message': 'Ignored generic'})
    with pytest.raises(RuntimeError, match='Continue the original setup to inspect it'):
        sandbox.check_setup(str(tmp_path), action='setup-recover')
