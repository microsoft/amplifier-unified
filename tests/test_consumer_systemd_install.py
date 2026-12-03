"""The native fixture cannot inspect or stop a service without proved isolation."""
import ast
import json
from pathlib import Path
import runpy
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize("wrong", ["uid", "home", "namespace", "interfaces"])
def test_guard_precedes_output_and_all_service_operations(tmp_path, monkeypatch, wrong):
    import os
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getuid", lambda: 20072, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "task-home")
    monkeypatch.setattr(Path, "readlink", lambda path: Path("net:[222]"))
    monkeypatch.setattr(socket, "if_nameindex", lambda: [(1, "lo")] if wrong != "interfaces" else [(1, "lo"), (2, "eth0")])
    resource = {"uid": 20072 if wrong != "uid" else 1,
                "home": str(tmp_path / ("other-home" if wrong == "home" else "task-home")),
                "managerNamespace": "net:[222]", "initNamespace": "net:[222]" if wrong == "namespace" else "net:[111]"}
    path = tmp_path / "resource.json"
    path.write_text(json.dumps(resource))
    output = tmp_path / "evidence"
    fixture = Path(__file__).parent / "fixtures/consumer_systemd_install.py"
    monkeypatch.setattr(sys, "argv", [str(fixture), "--input", str(tmp_path / "input"),
                        "--output", str(output), "--resource", str(path)])
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("No service access before isolation"))
    with pytest.raises(RuntimeError, match="private service manager namespace"):
        runpy.run_path(str(fixture), run_name="__main__")
    assert not output.exists()


def test_canonical_fallback_carries_exact_fresh_discovery_witness(tmp_path, monkeypatch):
    # Extract the fixture's pure request orchestration without executing its
    # native-account/service harness. A real fresh discovery witness must reach
    # preparation intact; accepting null would hide the current public contract.
    from amplifier_web import consumer_setup_discovery as discovery
    fixture = Path(__file__).parent / "fixtures/consumer_systemd_install.py"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(discovery, "_manager", lambda path: "absent")
    monkeypatch.setattr(discovery.subprocess, "run", lambda *args, **kwargs: pytest.fail("No real service inspection"))
    root = tmp_path / "consumer"
    found = discovery.discover(root)
    assert found["kind"] == "fresh" and isinstance(found["selection"], dict)
    calls = []
    operation = {"id": "a" * 32, "root": str(root)}
    def action(value, label, timeout):
        calls.append(value)
        if value["action"] == "discover":
            return found
        if value["action"] == "prepare":
            assert value["selection"] is found["selection"]
            return {"status": "prepared", "canActivate": True, "operation": operation}
        return {"status": "ready", "operation": operation}
    syntax = ast.parse(fixture.read_text())
    function = next(node for node in ast.walk(syntax) if isinstance(node, ast.FunctionDef) and node.name == "setup_run")
    namespace = {"args": SimpleNamespace(installer=None), "action": action, "ROOT": root,
                 "selected": {"schemaVersion": 1, "action": "prepare", "destination": str(root)}}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(fixture), "exec"), namespace)
    assert namespace["setup_run"]("test", 10)["status"] == "ready"
    assert [value["action"] for value in calls] == ["discover", "prepare", "activate"]


def public_fixture():
    import importlib.util
    path = Path(__file__).parent / 'fixtures/consumer_systemd_install.py'
    spec = importlib.util.spec_from_file_location('installed_update_fixture', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def installed_request():
    f = public_fixture()
    def release(version, source, sequence):
        def artifact(name):
            return {'url': f'https://github.com/microsoft/amplifier-unified/releases/download/v{version}/{name}',
                    'size': 100, 'sha256': 'a' * 64}
        return {'version': version, 'source': source, 'recipeSha256': 'b' * 64, 'publicGateSha256': 'c' * 64,
                'recipe': {'schemaVersion': 1, 'kind': 'amplifier-release', 'target': 'linux-aarch64',
                           'version': version, 'revision': source, 'sequence': sequence,
                           **{name: artifact(name + '.zip') for name in ('application', 'runtime', 'manifest')}}}
    return {'schemaVersion': 1, 'case': f.CASE, 'home': '/home/lifecycle42', 'uid': 20073,
            'root': '/home/lifecycle42/Installed Amplifier 014142', 'output': '/home/lifecycle42/' + f.CASE,
            'inputs': '/home/lifecycle42/public-inputs-014142', 'controller': '/home/lifecycle42/verified-seed-014142',
            'port': 18461, 'baseline': release(f.BASELINE[0], f.BASELINE[1], 41),
            'target': release('0.141.43', 'd' * 40, 42),
            'fixtureHashes': {name: 'e' * 64 for name in f.FIXTURES}}


@pytest.mark.parametrize('change', [lambda v: v.update(key='not permitted'),
    lambda v: v.update(root='/home/lifecycle42/original-014142'),
    lambda v: v.update(schemaVersion=True), lambda v: v.update(uid=0),
    lambda v: v['target'].update(source=None), lambda v: v['target'].update(publicGateSha256=None),
    lambda v: v['target']['recipe'].update(revision='e' * 40),
    lambda v: v['baseline'].update(source='e' * 40),
    lambda v: v['fixtureHashes'].pop('consumer_api_model.py')])
def test_installed_request_rejects_unbound_release_or_resource_before_effects(installed_request, change, monkeypatch):
    f = public_fixture()
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('No process'))
    change(installed_request)
    with pytest.raises(ValueError):
        f.update_request(installed_request)


def test_complete_request_accepts_only_the_frozen_two_release_recipe(installed_request):
    f = public_fixture()
    assert f.update_request(installed_request) is installed_request
    from amplifier_web.consumer_setup_operations import prepare
    # Validation uses the actual canonical recipe owner, not a fixture-only shape.
    assert callable(prepare)


@pytest.mark.parametrize('phase,namespace,manager,interfaces', [
    ('install', 'net:[1]', 'net:[1]', [(1, 'lo')]),
    ('install', 'net:[2]', 'net:[3]', [(1, 'lo')]),
    ('install', 'net:[2]', 'net:[2]', [(1, 'lo'), (2, 'eth0')]),
    ('journey', 'net:[2]', 'net:[2]', [(1, 'lo')])])
def test_installed_phase_network_guard_precedes_output_and_product_load(installed_request, monkeypatch,
                                                                       phase, namespace, manager, interfaces):
    import os
    f = public_fixture()
    monkeypatch.setattr(os, 'getuid', lambda: 20073)
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(Path, 'home', lambda: Path('/home/lifecycle42'))
    monkeypatch.setattr(os, 'readlink', lambda name: namespace if name == '/proc/self/ns/net' else manager)
    monkeypatch.setattr(f, 'process_birth', lambda pid: '100')
    monkeypatch.setattr(Path, 'stat', lambda path, **kw: SimpleNamespace(st_uid=20073))
    monkeypatch.setattr(socket, 'if_nameindex', lambda: interfaces)
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('No output'))
    resource = {'schemaVersion': 1, 'guestUuid': f.GUEST, 'taskId': f.TASK, 'uid': 20073,
                'home': '/home/lifecycle42', 'managerNamespace': manager,
                'initNamespace': 'net:[1]', 'managerPid': 123, 'managerBirth': '100'}
    with pytest.raises(ValueError, match='network phase'):
        f.InstalledJourney(installed_request, resource, phase)


@pytest.fixture
def installed_admission(installed_request, monkeypatch):
    """Keep the actual admission owner while substituting already-tested inputs."""
    import hashlib
    import os
    import amplifier_web
    from amplifier_web import consumer_composition, consumer_runtime
    f = public_fixture()
    resource = {'schemaVersion': 1, 'guestUuid': f.GUEST, 'taskId': f.TASK, 'uid': 20073,
                'home': '/home/lifecycle42', 'managerNamespace': 'net:[2]',
                'initNamespace': 'net:[1]', 'managerPid': 123, 'managerBirth': '100'}
    observed = {'namespace': 'net:[2]', 'birth': '100', 'uid': 20073,
                'namespaceReads': [], 'birthReads': [], 'artifacts': []}
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(os, 'getuid', lambda: 20073)
    monkeypatch.setattr(Path, 'home', lambda: Path('/home/lifecycle42'))
    original_readlink = os.readlink
    def readlink(path):
        if not str(path).startswith('/proc/'):
            return original_readlink(path)
        observed['namespaceReads'].append(path)
        if path != '/proc/self/ns/net':
            raise PermissionError(path)
        if isinstance(observed['namespace'], Exception):
            raise observed['namespace']
        return observed['namespace']
    monkeypatch.setattr(os, 'readlink', readlink)
    monkeypatch.setattr(socket, 'if_nameindex', lambda: [(1, 'lo')])
    def birth(pid):
        observed['birthReads'].append(pid)
        return observed['birth']
    monkeypatch.setattr(f, 'process_birth', birth)
    original_stat = Path.stat
    def stat(path, **kw):
        if path == Path('/proc/123'):
            return SimpleNamespace(st_uid=observed['uid'])
        if path == Path('/home/lifecycle42'):
            return SimpleNamespace(st_uid=20073)
        return original_stat(path, **kw)
    monkeypatch.setattr(Path, 'stat', stat)
    fixture = b'qualified fixture input'
    recipe = json.dumps(installed_request['baseline']['recipe']).encode()
    installed_request['fixtureHashes'] = dict.fromkeys(f.FIXTURES, hashlib.sha256(fixture).hexdigest())
    installed_request['baseline']['recipeSha256'] = hashlib.sha256(recipe).hexdigest()
    monkeypatch.setattr(f, 'proof_api', lambda: SimpleNamespace(
        read=lambda path: recipe if path.name == 'recipe.json' else fixture))
    monkeypatch.setattr(amplifier_web, '__file__', str(Path(installed_request['controller']) / 'amplifier_web/__init__.py'))
    monkeypatch.setattr(consumer_runtime, 'load_runtime', lambda *a, **kw: SimpleNamespace(
        python=Path(sys.executable), manifest={'version': f.BASELINE[0], 'source': f.BASELINE[1]}))
    monkeypatch.setattr(consumer_composition, 'verify_artifact', lambda path, expected: observed['artifacts'].append(path.name))
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('No output'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('No process or service effect'))
    return f, installed_request, resource, observed


@pytest.mark.parametrize('phase', ['install', 'journey'])
def test_original_root_namespace_proof_needs_no_peer_proc_access(installed_admission, phase):
    f, value, resource, observed = installed_admission
    if phase == 'journey':
        resource['managerNamespace'] = observed['namespace'] = resource['initNamespace']
    assert f.admitted(value, resource, phase) is value
    assert observed['namespaceReads'] == ['/proc/self/ns/net']
    assert observed['birthReads'] == [123, 123]
    assert observed['artifacts'] == ['application.zip', 'runtime.zip', 'manifest.json']


@pytest.mark.parametrize('field,value', [
    ('managerNamespace', 'net:[3]'), ('managerNamespace', 'unobserved'),
    ('managerNamespace', None), ('initNamespace', 'unobserved'),
    ('initNamespace', None), ('managerPid', 124), ('managerPid', True),
    ('managerBirth', '101'), ('managerBirth', None), ('managerBirth', 100),
    ('uid', 20074), ('guestUuid', 'foreign'), ('taskId', 'foreign')])
def test_changed_or_malformed_original_resource_refuses_before_effects(installed_admission, field, value):
    f, request, resource, observed = installed_admission
    resource[field] = value
    with pytest.raises((ValueError, FileNotFoundError)):
        f.InstalledJourney(request, resource, 'install')
    assert observed['artifacts'] == []


@pytest.mark.parametrize('phase', ['observe', '', None])
def test_unknown_network_phase_refuses_before_effects(installed_admission, phase):
    f, value, resource, observed = installed_admission
    with pytest.raises(ValueError, match='network phase'):
        f.InstalledJourney(value, resource, phase)
    assert observed['artifacts'] == []


@pytest.mark.parametrize('field,value', [('birth', None), ('birth', '101'), ('uid', 20074)])
@pytest.mark.parametrize('when', ['before', 'after'])
def test_manager_replacement_or_foreign_uid_refuses_before_effects(installed_admission, monkeypatch,
                                                                 field, value, when):
    from amplifier_web import consumer_composition
    f, request, resource, observed = installed_admission
    if when == 'before':
        observed[field] = value
    else:
        def verify(path, expected):
            observed['artifacts'].append(path.name)
            if path.name == 'manifest.json':
                observed[field] = value
        monkeypatch.setattr(consumer_composition, 'verify_artifact', verify)
    with pytest.raises(ValueError, match='manager identity changed'):
        f.InstalledJourney(request, resource, 'install')
    assert len(observed['artifacts']) == (0 if when == 'before' else 3)


def test_unreadable_self_namespace_is_not_replaced_by_original_proof(installed_admission):
    f, request, resource, observed = installed_admission
    observed['namespace'] = PermissionError('self namespace unavailable')
    with pytest.raises(PermissionError, match='self namespace'):
        f.InstalledJourney(request, resource, 'install')
    assert observed['artifacts'] == []


def available_public_update(target):
    return {'status': 'update', 'revision': target['source'], 'latest': 'v' + target['version'],
            'consumerBundle': {'recipe': target['recipe']},
            'releaseRecipe': {'sha256': target['recipeSha256']}}


async def test_public_check_observer_accepts_actual_manager_app_available_outcome(
        installed_request, isolated_shared_session_files, tmp_path, monkeypatch):
    from amplifier_web import app_updates
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    class Runtime:
        async def close(self): pass
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(tmp_path / 'app'))
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    manager = service.update_manager = UpdateManager(service)
    application = available_public_update(installed_request['target'])
    async def check(**kw): return application
    async def inventory(**kw): pytest.fail('An available app precedes component inventory')
    monkeypatch.setattr(app_updates, 'check', check)
    monkeypatch.setattr(manager, 'inventory_sources', inventory)
    try:
        await manager.check()
        assert service.state['updates']['phase'] == 'available'
        assert public_fixture().checked_application(service.state, installed_request['target']) == application
    finally:
        await service.close()


@pytest.mark.parametrize('change', [
    lambda u: u.update(phase='checked'), lambda u: u.update(phase='unknown'),
    lambda u: u.update(phase='error'), lambda u: u.update(phase='interrupted'),
    lambda u: u.update(error='unconfirmed'), lambda u: u.update(pendingApp={'generation': 'a'}),
    lambda u: u.update(pendingReplacement={'id': 'unknown'}), lambda u: u.update(appAvailable=False),
    lambda u: u.update(sequence={'stage': 'included'}),
    lambda u: u['application'].update(status='check_failed'),
    lambda u: u['application'].update(revision='f' * 40),
    lambda u: u['application'].update(latest='v0.141.42'),
    lambda u: u['application'].update(canInstall=False),
    lambda u: u['application'].update(waitingForSettlement=True),
    lambda u: u['application'].update(consumerBundle={'recipe': {}}),
    lambda u: u['application'].update(releaseRecipe={'sha256': 'f' * 64}),
])
def test_public_check_observer_refuses_wrong_or_uncertain_outcome(installed_request, change):
    import copy
    target = installed_request['target']
    updates = {'phase': 'available', 'appAvailable': True, 'sequence': {'stage': 'application'},
               'application': copy.deepcopy(available_public_update(target))}
    change(updates)
    with pytest.raises((ValueError, RuntimeError)):
        public_fixture().checked_application({'updates': updates}, target)


def test_public_check_observer_waits_only_while_checking(installed_request):
    assert public_fixture().checked_application({'updates': {'phase': 'checking'}},
                                                installed_request['target']) is None


async def test_staged_observer_waits_for_actual_lock_bound_offer(installed_request):
    import asyncio
    from amplifier_web.update_restart import publish_targets
    target = installed_request['target']
    blocker = {'kind': 'runtime', 'sessionId': 'owned-work'}
    updates = {'phase': 'app-staged', 'application': available_public_update(target),
               'pendingApp': {**available_public_update(target), 'generation': 'a' * 32, 'attemptId': 'attempt'},
               'blockers': [blocker]}
    manager = SimpleNamespace(closed=False, awaiting_restart=lambda: False,
        lock=asyncio.Lock(), app_blockers=lambda: [blocker],
        service=SimpleNamespace(state={'updates': updates}, instance_id='host', runtime=SimpleNamespace(workers={})))
    f = public_fixture()
    await manager.lock.acquire()
    publish_targets(manager)
    assert updates['updateAction']['phase'] == 'unavailable'
    assert f.staged_application(manager.service.state, target, 'owned-work') is None
    manager.lock.release()
    publish_targets(manager)
    assert f.staged_application(manager.service.state, target, 'owned-work') is updates
    updates['pendingApp']['revision'] = 'f' * 40
    with pytest.raises(ValueError, match='target changed'):
        f.staged_application(manager.service.state, target, 'owned-work')


@pytest.mark.parametrize('phase', ['error', 'interrupted', 'activating', 'unknown'])
def test_staged_observer_does_not_hide_failed_or_unknown_operation(installed_request, phase):
    with pytest.raises((RuntimeError, ValueError)):
        public_fixture().staged_application({'updates': {'phase': phase}},
                                            installed_request['target'], 'owned-work')


def test_lost_action_response_is_recorded_once_and_never_replayed(tmp_path):
    f = public_fixture()
    calls = []
    def lost(*a, **kw):
        calls.append((a, kw)); raise TimeoutError('lost original response')
    proof = f.InstalledJourney.__new__(f.InstalledJourney)
    proof.path = tmp_path / 'journey.json'
    proof.record = {'actions': {}}
    proof.host = SimpleNamespace(command=lambda identity: (False, None), http=lost)
    with pytest.raises(TimeoutError):
        proof.action('wait-a', 'updates.waitForIdle', {'original': 'target'})
    assert json.loads(proof.path.read_text())['actions']['wait-a']['status'] == 'issued'
    with pytest.raises(RuntimeError, match='do not replay'):
        proof.action('wait-a', 'updates.waitForIdle', {'original': 'target'})
    assert len(calls) == 1


@pytest.fixture
def after_check_inputs(installed_request, monkeypatch):
    import copy
    import hashlib
    f = public_fixture(); api = f.proof_api()
    actions = {'provider': 'providers.save', 'work-chat': 'session.create', 'work-naming': 'session.naming',
               'held-chat': 'session.create', 'held-naming': 'session.naming', 'held-stop': 'conversation.stop',
               'held-input': 'conversation.send', 'draft': 'view.update', 'work': 'runtime.control', 'check': 'updates.check'}
    session = {'id': 'work', 'selection': {'model': 'fixture'}, 'queuedMessages': None}
    original = {'case': f.CASE, 'phase': 'journey', 'status': 'failed-or-unknown', 'errorType': 'TimeoutError',
        'error': 'Unconfirmed original public43 check; no effect was retried', 'requestDigest': api.digest(installed_request),
        'actions': {step: {'id': f.command_id(step), 'action': action, 'status': 'accepted'} for step, action in actions.items()},
        'effects': {'online-start': {'status': 'completed'}}, 'workWitness': {'pid': 123, 'birth': '100'},
        'chats': {'work': 'work', 'held': 'held'}, 'beforeHealth': {'instanceId': 'original', 'dataIdentity': 'data'},
        'beforeService': {'MainPID': '9', 'ActiveState': 'active', 'InvocationID': 'original'},
        'preservedBefore': {'held': 'unchanged'}, 'workPreservedBefore': f.work_preservation(session)}
    terminal = {'status': 'original-owned-work-terminal-without-replay',
        'management': {'phase': 'ready', 'error': None}, 'heldPreserved': True, 'workPreserved': True,
        'toolResult': {'callId': 'old-tool', 'result': {'success': False, 'output': {
            'returncode': 1, 'stderr': 'TimeoutError: The owned command reached its fixed bound without release'}}},
        'child': {'pid': 123, 'birth': '100', 'currentBirth': None, 'releasedFile': False, 'completedFile': False},
        'commandReceipts': {step: {'accepted': True, 'id': f.command_id(step)} for step in actions},
        'provider': {'id': f.CASE, 'module': 'provider-openai', 'baseUrl': 'http://127.0.0.1:44051/v1'}}
    records = {'request': copy.deepcopy(installed_request), 'journey': original, 'terminal': terminal}
    descriptor = {'schemaVersion': 1,
        'request': {'path': '/home/lifecycle42/installed-update-fixtures-163bd/request.json'},
        'journey': {'path': installed_request['output'] + '/journey.json'},
        'terminal': {'path': str(Path(f.__file__).with_name('original-work-terminal.json').resolve())}}
    raws = {}
    def freeze():
        for name in ('request', 'journey', 'terminal'):
            raw = json.dumps(records[name]).encode(); descriptor[name]['sha256'] = hashlib.sha256(raw).hexdigest()
            raws[descriptor[name]['path']] = raw
            if name != 'terminal': terminal['original' + name.title() + 'Sha256'] = descriptor[name]['sha256']
    freeze()
    monkeypatch.setattr(f, 'proof_api', lambda: SimpleNamespace(read=lambda path, **kw: raws[str(path)], digest=api.digest))
    return f, installed_request, descriptor, records, freeze, session


def test_after_check_accepts_only_hash_bound_original_records(after_check_inputs):
    f, value, descriptor, records, _, _ = after_check_inputs
    assert f.continuation_records(value, descriptor) == (records['journey'], records['terminal'])
    descriptor['journey']['sha256'] = '0' * 64
    with pytest.raises(ValueError, match='observation changed'): f.continuation_records(value, descriptor)


@pytest.mark.parametrize('change', [
    lambda r: r['journey'].update(status='started'), lambda r: r['journey'].update(phase='install'),
    lambda r: r['journey'].update(errorType='RuntimeError'), lambda r: r['journey']['actions'].pop('check'),
    lambda r: r['journey']['actions']['work'].update(status='issued'),
    lambda r: r['terminal']['management'].update(phase='running'),
    lambda r: r['terminal']['toolResult']['result'].update(success=True),
    lambda r: r['terminal']['toolResult']['result']['output'].update(returncode=0),
    lambda r: r['terminal']['child'].update(currentBirth='100'), lambda r: r['terminal']['child'].update(pid=124),
    lambda r: r['terminal']['child'].update(releasedFile=True), lambda r: r['terminal'].update(heldPreserved=False),
    lambda r: r['terminal']['provider'].update(baseUrl='http://example.invalid:44051/v1'),
    lambda r: r['request']['fixtureHashes'].update(consumer_api_model_py='f' * 64),
])
def test_after_check_refuses_wrong_incomplete_or_changed_original(after_check_inputs, change):
    f, value, descriptor, records, freeze, _ = after_check_inputs
    change(records); freeze()
    with pytest.raises(ValueError): f.continuation_records(value, descriptor)


@pytest.fixture
def guarded_after_check(after_check_inputs, monkeypatch):
    import copy
    f, value, descriptor, _, _, session = after_check_inputs
    proof = f.InstalledJourney.__new__(f.InstalledJourney)
    proof.original, proof.terminal = f.continuation_records(value, descriptor)
    proof.value = value; proof.root = Path(value['root']); proof.output = Path(value['output'])
    proof.record = {'phase': 'after-check', 'actions': {}, 'effects': {}}
    observed = {'health': copy.deepcopy(proof.original['beforeHealth']), 'birth': None,
                'extraCommand': None, 'changedReceipt': False, 'phase': 'available', 'work': session}
    monkeypatch.setattr(proof, 'health', lambda selected: observed['health'])
    monkeypatch.setattr(f, 'service_state', lambda: proof.original['beforeService'])
    monkeypatch.setattr(proof, 'protected', lambda sid: proof.original['preservedBefore'])
    monkeypatch.setattr(f, 'process_birth', lambda pid: observed['birth'])
    monkeypatch.setattr(proof, 'state', lambda: {'updates': {'phase': observed['phase'], 'appAvailable': True,
        'sequence': {'stage': 'application'}, 'application': available_public_update(value['target'])}})
    monkeypatch.setattr(proof, 'saved_record', lambda kind, key: {'tool.invoke': proof.terminal['toolResult']}
        if kind == 'runtime' else {proof.original['actions']['work']['id']: proof.terminal['management']})
    receipts = {f.command_id(step): receipt for step, receipt in proof.terminal['commandReceipts'].items()}
    def command(identity):
        if identity == observed['extraCommand']: return True, None
        if identity in receipts: return True, {} if observed['changedReceipt'] else receipts[identity]
        return False, None
    proof.host = SimpleNamespace(command=command, session=lambda sid: observed['work'])
    return f, proof, observed


def test_after_check_guard_revalidates_instance_terminal_receipts_and_new_ids(guarded_after_check):
    f, proof, _ = guarded_after_check
    assert proof.require_original() == 44051
    assert all(proof.action_id(step) != f.command_id(step) for step in f.COMMANDS)


@pytest.mark.parametrize('change', [
    lambda f, p, o: o.update(birth='100'), lambda f, p, o: o['health'].update(instanceId='replacement'),
    lambda f, p, o: o.update(phase='checking'), lambda f, p, o: o.update(changedReceipt=True),
    lambda f, p, o: o.update(extraCommand=f.command_id('app')),
    lambda f, p, o: o.update(extraCommand=f.continuation_id('work')),
    lambda f, p, o: o.update(work={'id': 'another-chat'}),
])
def test_after_check_live_guard_refuses_replacement_pending_or_prior_effect(guarded_after_check, change):
    f, proof, observed = guarded_after_check
    change(f, proof, observed)
    with pytest.raises(ValueError): proof.require_original()


def test_after_check_enters_shared_tail_without_start_seed_provider_save_or_check(guarded_after_check, monkeypatch):
    f, proof, _ = guarded_after_check; calls = []
    class Listener:
        def __init__(self, *, port): calls.append(('port', port))
        def __enter__(self): return self
        def __exit__(self, *args): calls.append('listener-closed')
    monkeypatch.setattr(f, 'NoInference', Listener)
    monkeypatch.setattr(proof, 'save', lambda: None)
    monkeypatch.setattr(proof, 'setup', lambda *a: pytest.fail('No service start replay'))
    monkeypatch.setattr(proof, 'seed_chats', lambda: pytest.fail('No seed or held-input replay'))
    monkeypatch.setattr(proof, 'action', lambda *a: pytest.fail('No provider/check/work replay'))
    monkeypatch.setattr(proof, 'exercise_update', lambda provider, chats, before, **kw: calls.append(('tail', kw)))
    proof.after_check()
    assert calls == [('port', 44051), ('tail', {'already_checked': True}), 'listener-closed']
    assert proof.record['status'] == 'complete' and proof.original['status'] == 'failed-or-unknown'


def test_after_check_retains_only_confirmed_stopped_registration(tmp_path, monkeypatch):
    f = public_fixture(); proof = f.InstalledJourney.__new__(f.InstalledJourney)
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    unit = tmp_path / '.config/systemd/user/amplifier-unified.service'
    unit.parent.mkdir(parents=True); unit.write_text('original registration')
    proof.record = {'effects': {'stop': {'status': 'issued'}}}
    proof.effect = lambda *a: pytest.fail('Retained registration must not be uninstalled')
    with pytest.raises(ValueError, match='stop is not confirmed'): proof.cleanup_registration(retain=True)
    proof.record['effects']['stop'] = {'status': 'completed', 'result': {'MainPID': '0', 'ActiveState': 'inactive'}}
    proof.cleanup_registration(retain=True)
    assert proof.record['cleanup']['serviceRegistrationRetained'] is True
    assert unit.read_text() == 'original registration'


def test_preexisting_command_even_without_receipt_is_never_replayed(tmp_path):
    f = public_fixture()
    proof = f.InstalledJourney.__new__(f.InstalledJourney)
    proof.path = tmp_path / 'journey.json'; proof.record = {'actions': {}}
    proof.host = SimpleNamespace(command=lambda identity: (True, None),
                                 http=lambda *a, **kw: pytest.fail('No action'))
    with pytest.raises(RuntimeError, match='do not replay'):
        proof.action('work', 'runtime.control', {})
    assert not proof.path.exists()


def test_refusal_requires_exact_status_and_absent_durable_command(tmp_path):
    f = public_fixture()
    calls = []
    proof = f.InstalledJourney.__new__(f.InstalledJourney)
    proof.path = tmp_path / 'journey.json'; proof.record = {'actions': {}}
    present = False
    def response(*args, **kw):
        nonlocal present
        calls.append(kw)
        present = True  # A purported refusal that actually recorded a command.
        return {'code': 'update_waiting_for_idle'}
    proof.host = SimpleNamespace(command=lambda identity: (present, None), http=response)
    with pytest.raises(RuntimeError, match='durable command'):
        proof.action('refused-tool', 'runtime.control', {}, refused=True)
    assert calls == [{'expected_status': 409}]
    assert json.loads(proof.path.read_text())['actions']['refused-tool']['status'] == 'issued'


def test_no_inference_provider_lists_only_and_records_rejected_post():
    import http.client
    f = public_fixture()
    with f.NoInference() as server:
        client = http.client.HTTPConnection('127.0.0.1', server.server.server_port, timeout=2)
        client.request('GET', '/v1/models')
        response = client.getresponse()
        assert response.status == 200 and json.loads(response.read())['data'][0]['id'] == 'gpt-4.1-mini'
        client.close()
        server.require_no_inference()
        client = http.client.HTTPConnection('127.0.0.1', server.server.server_port, timeout=2)
        client.request('POST', '/v1/responses', b'{}')
        response = client.getresponse(); assert response.status == 503; response.read(); client.close()
        with pytest.raises(RuntimeError, match='unexpected provider request'):
            server.require_no_inference()
    assert not server.thread.is_alive()


@pytest.mark.skipif(sys.platform != 'linux', reason='Real Linux owned process and nofollow descriptor boundary')
@pytest.mark.parametrize('signal', ['original', 'wrong', 'symlink'])
def test_real_owned_child_finishes_only_for_exact_private_release(tmp_path, monkeypatch, signal):
    import hashlib
    import os
    import time
    if os.getuid() == 0:
        pytest.skip('The disposable foreground fixture refuses root')
    f = public_fixture()
    directory = tmp_path / 'work'; directory.mkdir(mode=0o700)
    request = {'schemaVersion': 1, 'uid': os.getuid(), 'directory': str(directory),
        'nonce': 'a' * 32, 'seconds': 3, 'python': sys.executable,
        'fixtureSha256': hashlib.sha256(Path(f.__file__).read_bytes()).hexdigest()}
    path = directory / 'request.json'; path.write_text(json.dumps(request)); path.chmod(0o600)
    env = {**os.environ, 'HOME': str(tmp_path)}
    process = subprocess.Popen([sys.executable, '-B', '-I', f.__file__, '--owned-work', str(path)],
                               env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 3
        while not (directory / 'ready.json').exists() and process.poll() is None and time.monotonic() < deadline:
            time.sleep(.02)
        assert (directory / 'ready.json').exists(), process.communicate(timeout=1)
        witness = json.loads((directory / 'ready.json').read_text())
        assert witness['pid'] == process.pid and witness['birth'] == f.process_birth(process.pid)
        f.require_work(witness, request)
        if signal == 'original':
            assert f.release_work(request, witness)['signalWritten'] is True
        elif signal == 'wrong':
            (directory / 'release.json').write_text(json.dumps({**witness, 'nonce': 'b' * 32}))
            (directory / 'release.json').chmod(0o600)
        else:
            (directory / 'release.json').symlink_to(path)
        stdout, stderr = process.communicate(timeout=5)
        assert stdout == b''
        if signal == 'original':
            assert process.returncode == 0, stderr
            assert json.loads((directory / 'completed.json').read_text()) == witness | {'released': True}
        else:
            assert process.returncode != 0
            assert not (directory / 'completed.json').exists()
    finally:
        if process.poll() is None:
            # Unit-test process only; never used by the installed driver.
            process.kill(); process.communicate(timeout=5)


@pytest.mark.parametrize('result', [None, {}, {'success': False, 'error': {'message': 'Denied'}},
                                    {'success': True, 'output': {'returncode': 1}},
                                    {'success': True, 'output': {}}])
def test_tool_success_requires_original_return_code_not_merely_exit_or_receipt(result):
    f = public_fixture()
    with pytest.raises(RuntimeError):
        f.require_tool_result({'callId': 'original', 'result': result})
    assert f.require_tool_result({'callId': 'original', 'result': {'success': True, 'output': {'returncode': 0}}})


def test_preservation_does_not_accept_hidden_model_generation():
    f = public_fixture()
    with pytest.raises(ValueError, match='model generation'):
        f.work_preservation({'id': 'owned', 'generations': [{'id': 'unexpected'}]})


async def test_seed_uses_actual_public_action_schemas_and_saved_stop_queue(tmp_path):
    import asyncio
    from jsonschema import validate
    from amplifier_web.service import AppService, ACTION_DEFINITIONS
    from test_service import Runtime
    f = public_fixture()
    app = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    loop = asyncio.get_running_loop()
    calls = []
    proof = f.InstalledJourney.__new__(f.InstalledJourney)
    async def dispatch(step, action, args):
        validate(args, ACTION_DEFINITIONS[action][1])
        calls.append(action)
        return await app.dispatch(action, args, origin='ui', command_id=f.command_id(step), include_state=False)
    proof.action = lambda step, action, args: asyncio.run_coroutine_threadsafe(
        dispatch(step, action, args), loop).result(timeout=10)
    proof.host = SimpleNamespace(session=lambda sid: dict(app._session(sid)))
    try:
        chats = await asyncio.to_thread(proof.seed_chats)
        held = app._session(chats['held'])
        assert held['interruptionRevision'] == 1
        assert held['queuedMessages']['status'] == 'held'
        assert len(held['queuedMessages']['items']) == 1
        assert app.state['view']['draft'] == 'Keep this unsent installed-update draft.'
        assert app._session(chats['work']).get('collaborationGeneration') is None
        assert calls.count('conversation.send') == 1
        assert not app.tasks
    finally:
        await app.close()


@pytest.fixture
def maintenance_request():
    f = public_fixture()
    return {'schemaVersion': 1, 'case': f.MAINTENANCE_CASE, 'home': '/home/lifecycle42',
        'uid': 20073, 'root': '/home/lifecycle42/Installed Amplifier 014142',
        'output': '/home/lifecycle42/' + f.MAINTENANCE_CASE, 'port': 18461,
        'release': {'version': '0.141.44', 'source': f.MAINTENANCE_SOURCE, 'manifestSha256': 'a'*64,
                    'publicGateSha256': 'b'*64, 'adoptionReceiptSha256': 'c'*64},
        'provider': {'id': f.CASE, 'module': 'provider-openai', 'baseUrl': 'http://127.0.0.1:18873/v1'},
        'priorStoppedSha256': f.STOPPED43_SHA, 'settingsSha256': 'd'*64,
        'fixtureHashes': {name: 'e'*64 for name in f.FIXTURES}}


@pytest.mark.parametrize('change', [
    lambda v: v.update(schemaVersion=True), lambda v: v.update(uid=0),
    lambda v: v.update(root='/home/lifecycle42/other'),
    lambda v: v.update(output='/home/lifecycle42/installed-014142-to-014143'),
    lambda v: v.update(priorStoppedSha256='0'*64),
    lambda v: v['release'].update(version='0.141.43'),
    lambda v: v['release'].update(source='d'*40),
    lambda v: v['release'].update(publicGateSha256=None),
    lambda v: v['release'].update(adoptionReceiptSha256=None),
    lambda v: v['release'].update(manifestSha256=None),
    lambda v: v['provider'].update(baseUrl='https://api.openai.com/v1'),
    lambda v: v['provider'].update(id='new-connection'),
    lambda v: v['fixtureHashes'].pop('consumer_api_model.py'),
    lambda v: v.update(force=True)])
def test_maintenance_requires_closed_adopted_release_before_effects(maintenance_request, monkeypatch, change):
    f = public_fixture()
    assert f.maintenance_request(maintenance_request) is maintenance_request
    change(maintenance_request)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('No process'))
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('No output'))
    with pytest.raises(ValueError):
        f.InstalledMaintenance(maintenance_request, {})


@pytest.mark.parametrize('result', [None, {}, {'phase': 'error', 'error': 'unknown'},
    {'phase': 'error', 'preferenceEffect': 'started'}, {'phase': 'ready', 'error': 'still failed'}])
def test_maintenance_never_infers_completion_or_no_effect(result):
    f = public_fixture()
    with pytest.raises(ValueError):
        f.maintenance_result(result)
    with pytest.raises(ValueError):
        f.maintenance_result(result, no_effect=True)
    assert f.maintenance_result({'phase': 'ready', 'error': None}) == {'phase': 'ready', 'error': None}
    assert f.maintenance_result({'phase': 'error', 'error': 'stale', 'preferenceEffect': 'none'}, no_effect=True)


def test_original_result_detail_keeps_closed_no_effect_field():
    f = public_fixture()
    value = {'phase': 'error', 'error': 'stale', 'preferenceEffect': 'none'}
    detail = {'type': 'object', 'total': 3, 'nextOffset': None,
              'items': [{'key': key, 'value': item} for key, item in value.items()]}
    assert f.maintenance_detail(detail) == value
    with pytest.raises(ValueError):
        f.maintenance_detail({**detail, 'nextOffset': 2, 'items': detail['items'][:2]})
    with pytest.raises(ValueError):
        f.maintenance_detail({**detail, 'items': [detail['items'][0]]*3})


def repair_plan():
    return {'schemaVersion': 1, 'event': 'plan', 'token': 'a'*32, 'action': 'repair',
            'channel': 'recommended', 'version': '0.141.44', 'installedVersion': '0.141.44',
            'canConfirm': True, 'requiresPrivateFolder': False, 'message': 'Repair Amplifier'}


@pytest.mark.parametrize('change', [lambda v: v.update(version='0.141.45'),
    lambda v: v.update(installedVersion='0.141.43'), lambda v: v.update(action='update'),
    lambda v: v.update(channel='experimental'), lambda v: v.update(canConfirm=False),
    lambda v: v.update(requiresPrivateFolder=True), lambda v: v.update(token=None),
    lambda v: v.update(override=True)])
def test_repair_driver_refuses_a_different_real_offer(change):
    f = public_fixture()
    plan = repair_plan()
    assert f.repair_offer(plan) == 'a'*32
    change(plan)
    with pytest.raises(ValueError):
        f.repair_offer(plan)


@pytest.mark.parametrize('mode,code,result', [
    ('cancel', 2, {'ok': True, 'status': 'cancelled'}),
    ('stale', 1, {'ok': False, 'status': 'failed', 'failurePhase': 'confirm'}),
    ('confirm', 0, {'ok': True, 'status': 'installed', 'canStart': True, 'channel': 'recommended',
                    'release': {'version': '0.141.44', 'revision': '948574db553786ee5f9e544a221682c639d05a84'}})])
def test_repair_terminal_is_exact_mode_exit_and_private_result(mode, code, result):
    f = public_fixture()
    frame = {'schemaVersion': 1, 'event': 'result', 'result': result}
    assert f.repair_outcome(mode, code, frame, result) == result
    with pytest.raises(ValueError):
        f.repair_outcome(mode, code+1, frame, result)
    with pytest.raises(ValueError):
        f.repair_outcome(mode, code, frame, {**result, 'unknown': True})


@pytest.mark.parametrize('failed_write', [False, True])
@pytest.mark.skipif(sys.platform != 'linux', reason='Installed maintenance uses the native Linux private-file and service owners')
async def test_installed_maintenance_seed_reset_stale_and_durable_restart_use_actual_owners(tmp_path, monkeypatch, failed_write):
    import asyncio
    import time
    from jsonschema import validate
    from amplifier_web.agent_state import read_state
    from amplifier_web import deployment_service
    from amplifier_web.management import Management
    from amplifier_web.service import AppService, ACTION_DEFINITIONS
    from test_service import Runtime
    f = public_fixture()
    f.time = SimpleNamespace(monotonic=time.monotonic, sleep=lambda delay: time.sleep(min(delay, .005)))
    root = tmp_path / 'installation'
    monkeypatch.setattr(deployment_service, 'registration', lambda home: (root / 'owned.service', b'original registration'))
    from filelock import FileLock
    for relative in f.COORDINATION_LOCKS:
        path = root / 'app' / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(str(path), mode=0o664):
            pass
        assert path.stat().st_mode & 0o777 == 0o664
    app = AppService(root / 'app', Runtime(), workspace=tmp_path)
    app.management = Management(app)
    shared = root / 'shared'; shared.mkdir(mode=0o700)
    (shared / 'settings.yaml').write_text('providers: []\n')
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.root, proof.output = root, tmp_path / 'evidence'
    proof.output.mkdir(mode=0o700)
    proof.path = proof.output / 'maintenance.json'
    proof.record = {'actions': {}, 'effects': {}}
    proof.client = f.maintenance_id('client')
    app.clients.attach(proof.client)
    app._save_changes()
    proof.host = f.proof_api().Host.__new__(f.proof_api().Host)
    proof.host.home = app.data_dir
    loop = asyncio.get_running_loop()
    calls = []
    async def dispatch(payload):
        validate(payload['args'], ACTION_DEFINITIONS[payload['action']][1])
        calls.append(payload)
        with app.clients.bind(proof.client):
            return await app.dispatch(payload['action'], payload['args'], origin='ui',
                command_id=payload['id'], include_state=False)
    proof.api = lambda method, path, payload=None: asyncio.run_coroutine_threadsafe(
        dispatch(payload), loop).result(timeout=10)
    try:
        sid = await asyncio.to_thread(proof.seed)
        before = await asyncio.to_thread(proof.preferences, 'before')
        # Match the installed canonical FileLock writers, including their mode.
        # These are coordination entries, never private configuration content.
        for relative in f.COORDINATION_LOCKS:
            path = app.data_dir / relative
            with FileLock(str(path), mode=0o664):
                pass
            assert path.stat().st_mode & 0o777 == 0o664
        protected = await asyncio.to_thread(proof.protected_maintenance)
        assert set(protected['coordinationLocks']) == f.COORDINATION_LOCKS
        assert protected['ownedDraft'] == 'Keep this private maintenance draft unsent.'
        assert app._session(sid)['queuedMessages']['status'] == 'held'
        assert app._session(sid)['interruptionRevision'] == 1
        token = await asyncio.to_thread(proof.preview, 'stale-preview')
        await asyncio.to_thread(proof.action, 'ordinary-edit', 'appearance.preferences.update', {
            'scope': 'shared', 'expectedRevision': before['appearance']['revision'], 'patch': {'scheme': 'light'}})
        intentional = await asyncio.to_thread(proof.preferences, 'changed')
        refused = await asyncio.to_thread(proof.apply_preferences, 'stale-apply', token, no_effect=True)
        assert refused['preferenceEffect'] == 'none'
        assert proof.retention() is None
        assert await asyncio.to_thread(proof.preferences, 'after-stale') == intentional
        token = await asyncio.to_thread(proof.preview, 'fresh-preview')
        if failed_write:
            original = app.management.notifications.reset_presentation
            def unknown_write(expected):
                original(expected)
                raise OSError('Unknown notification write outcome')
            monkeypatch.setattr(app.management.notifications, 'reset_presentation', unknown_write)
            with pytest.raises(ValueError, match='failed or unknown'):
                await asyncio.to_thread(proof.apply_preferences, 'apply-once', token)
            result = app.state['managementResults'][proof.action_id('apply-once')]
            assert result['phase'] == 'error' and 'preferenceEffect' not in result
            row = next(iter(proof.retention()['operations'].values()))
            assert row['state'] == 'unresolved' and row['preferenceEffect'] == 'started'
            with pytest.raises(RuntimeError, match='never replay'):
                await asyncio.to_thread(proof.apply_preferences, 'apply-once', token)
            return
        completed = await asyncio.to_thread(proof.apply_preferences, 'apply-once', token)
        assert completed == {'phase': 'ready', 'error': None}
        operation, ledger = await asyncio.to_thread(proof.committed_reset, None)
        archive = proof.archive(operation)
        assert archive['members'] == ['preferences.json'] and archive['notificationDeliveryCopied'] is False
        await asyncio.to_thread(proof.defaults, 'defaults', intentional)
        await asyncio.to_thread(proof.require_preserved, protected, 'reset')
        retained_id = proof.record['actions']['apply-once']['id']
        await app.close()
        app = AppService(root / 'app', Runtime(), workspace=tmp_path)
        app.management = Management(app)
        old_client = proof.client
        proof.client = f.maintenance_id('resumed-client')
        app.clients.attach(proof.client, resume=old_client)
        app._save_changes()
        def detail(method, path, payload=None):
            assert method == 'GET' and '&limit=3' in path
            identity = path.split('/managementResults/')[1].split('&')[0]
            with app.clients.bind(proof.client):
                return read_state(app.state_context(), {'path': '/managementResults/' + identity, 'limit': 3},
                                  resolve=app.state_resource, directory=app.directory)
        proof.api = detail
        assert proof.result_after_restart('apply-once') == completed
        assert proof.result_after_restart('stale-apply') == refused
        assert proof.retention() == ledger
        assert app.state['managementResults'][retained_id] == completed
        await asyncio.to_thread(proof.require_preserved, protected, 'restart')
        assert len([row for row in calls if row['action'] == 'maintenance.reset' and row['args'].get('apply')]) == 2
        assert not any(row['action'] in {'providers.save', 'providers.remove'} for row in calls)
    finally:
        await app.close()


@pytest.fixture
def maintenance_admission(maintenance_request, monkeypatch):
    import hashlib
    import os
    import amplifier_web
    from amplifier_web import consumer_installation, deployment_service
    f = public_fixture()
    value = maintenance_request
    root = Path(value['root'])
    observed = {'birth': '1234', 'namespace': 'net:[4]', 'source': f.MAINTENANCE_SOURCE,
                'version': '0.141.44', 'manifest': value['release']['manifestSha256'], 'registration': True}
    resource = {'schemaVersion': 1, 'guestUuid': f.GUEST, 'taskId': f.TASK, 'uid': 20073,
                'home': value['home'], 'managerNamespace': 'net:[4]', 'initNamespace': 'net:[4]',
                'managerPid': 123, 'managerBirth': '1234'}
    raw = b'fixed test source'
    value['settingsSha256'] = hashlib.sha256(raw).hexdigest()
    value['fixtureHashes'] = {name: value['settingsSha256'] for name in f.FIXTURES}
    api = f.proof_api()
    monkeypatch.setattr(api, 'read', lambda *a, **kw: raw)
    monkeypatch.setattr(sys, 'platform', 'linux')
    monkeypatch.setattr(os, 'getuid', lambda: 20073)
    monkeypatch.setattr(Path, 'home', lambda: Path(value['home']))
    monkeypatch.setattr(Path, 'resolve', lambda path, **kw: path)
    monkeypatch.setattr(Path, 'stat', lambda path, **kw: SimpleNamespace(st_uid=20073))
    monkeypatch.setattr(os, 'readlink', lambda path: observed['namespace'] if path == '/proc/self/ns/net'
                        else pytest.fail('No peer namespace access'))
    monkeypatch.setattr(f, 'process_birth', lambda pid: observed['birth'] if pid == 123 else None)
    monkeypatch.setattr(sys, 'executable', str(root / 'bootstrap/python/bin/python3'))
    monkeypatch.setattr(amplifier_web, '__file__', str(root / 'bootstrap/app/amplifier_web/__init__.py'))
    monkeypatch.setattr(consumer_installation, 'installed_target', lambda home: {'record': {'identity': 'actual'}})
    monkeypatch.setattr(consumer_installation, 'baseline_runtime', lambda home: SimpleNamespace(
        python=root / 'bootstrap/python/bin/python3', sha256=observed['manifest'],
        manifest={'version': observed['version'], 'source': observed['source']}))
    monkeypatch.setattr(consumer_installation, 'paths', lambda root, record: {
        'home': root / 'app', 'shared': root / 'shared', 'workspace': root / 'workspaces', 'ownership': root / 'ownership'})
    monkeypatch.setattr(deployment_service, 'registration', lambda home: ('existing', {'id': 'owned'}))
    monkeypatch.setattr(deployment_service, 'registration_targets', lambda *a, **kw: observed['registration'])
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('No output during admission'))
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('No service effect'))
    return f, value, resource, observed


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux account, absolute paths and /proc process identity')
def test_maintenance_admission_uses_installed_payload_and_self_namespace(maintenance_admission):
    f, value, resource, _ = maintenance_admission
    assert f.maintenance_admitted(value, resource) is value


@pytest.mark.parametrize('field,value', [('birth', '999'), ('namespace', 'net:[9]'),
    ('source', 'd'*40), ('version', '0.141.43'), ('manifest', 'd'*64), ('registration', False)])
@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux account, absolute paths and /proc process identity')
def test_maintenance_changed_guest_or_installed_binding_refuses(maintenance_admission, field, value):
    f, request, resource, observed = maintenance_admission
    observed[field] = value
    with pytest.raises(ValueError):
        f.maintenance_admitted(request, resource)


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux account, absolute paths and /proc process identity')
def test_maintenance_manager_cannot_change_during_payload_check(maintenance_admission, monkeypatch):
    f, value, resource, _ = maintenance_admission
    births = iter(['1234', '999'])
    monkeypatch.setattr(f, 'process_birth', lambda pid: next(births))
    with pytest.raises(ValueError, match='changed while'):
        f.maintenance_admitted(value, resource)


def test_maintenance_preexisting_command_refuses_without_send(tmp_path):
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.path = tmp_path / 'maintenance.json'
    proof.record = {'actions': {}}
    proof.host = SimpleNamespace(command=lambda identity: (True, None))
    proof.api = lambda *a, **kw: pytest.fail('No replay')
    with pytest.raises(RuntimeError, match='never replay'):
        proof.action('apply-once', 'maintenance.reset', {})
    assert not proof.path.exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='Real canonical Linux FileLock metadata')
def test_named_coordination_locks_keep_identity_without_reading_content(tmp_path, monkeypatch):
    import os
    from filelock import FileLock
    f = public_fixture()
    for relative in f.COORDINATION_LOCKS:
        path = tmp_path / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with FileLock(str(path), mode=0o664):
            pass
        before = f.coordination_lock(tmp_path, relative)
        assert before['mode'] & 0o777 == 0o664
        assert (before['uid'], before['links'], before['size']) == (os.getuid(), 1, 0)
        with FileLock(str(path), mode=0o664):
            assert f.coordination_lock(tmp_path, relative) == before
        with monkeypatch.context() as patch:
            patch.setattr(os, 'read', lambda *args: pytest.fail('No coordination content read'))
            patch.setattr(Path, 'read_bytes', lambda *args: pytest.fail('No coordination content read'))
            assert f.coordination_lock(tmp_path, relative) == before


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux lock identity and aliases')
@pytest.mark.parametrize('problem', ['unknown', 'content', 'symlink', 'parent-link', 'parent-writable',
    'parent-foreign', 'parent-replaced', 'hardlink', 'foreign', 'replaced'])
def test_coordination_metadata_refuses_impostors(tmp_path, monkeypatch, problem):
    import os
    from filelock import FileLock
    f = public_fixture()
    relative = 'config/auth/session-secret.lock'
    path = tmp_path / relative
    path.parent.mkdir(mode=0o700, parents=True)
    with FileLock(str(path), mode=0o664):
        pass
    if problem == 'unknown':
        path.rename(path.with_name('unrecognized.lock'))
        relative = 'config/auth/unrecognized.lock'
    elif problem == 'content':
        path.write_bytes(b'not coordination data')
    elif problem == 'symlink':
        path.rename(path.with_name('held'))
        path.symlink_to(path.with_name('held'))
    elif problem == 'parent-link':
        path.parent.rename(path.parent.with_name('held'))
        path.parent.symlink_to(path.parent.with_name('held'), target_is_directory=True)
    elif problem == 'parent-writable':
        path.parent.chmod(0o775)
    elif problem == 'parent-foreign':
        original_fstat = os.fstat
        def foreign_parent(fd):
            import stat
            info = original_fstat(fd)
            if stat.S_ISDIR(info.st_mode):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=info.st_uid+1)
            return info
        monkeypatch.setattr(os, 'fstat', foreign_parent)
    elif problem == 'parent-replaced':
        original_fstat = os.fstat
        changed = []
        def replace_parent(fd):
            import stat
            info = original_fstat(fd)
            if stat.S_ISREG(info.st_mode) and not changed:
                changed.append(True)
                path.parent.rename(path.parent.with_name('old-parent'))
                path.parent.mkdir(mode=0o700)
                path.touch(mode=0o664)
            return info
        monkeypatch.setattr(os, 'fstat', replace_parent)
    elif problem == 'hardlink':
        os.link(path, path.with_name('second'))
    elif problem == 'foreign':
        monkeypatch.setattr(os, 'getuid', lambda: path.stat().st_uid + 1)
    elif problem == 'replaced':
        original_open = os.open
        changed = []
        def replace_then_open(selected, flags, *args, **kwargs):
            if not changed:
                changed.append(True)
                path.rename(path.with_name('old'))
                path.touch(mode=0o664)
            return original_open(selected, flags, *args, **kwargs)
        monkeypatch.setattr(os, 'open', replace_then_open)
    with pytest.raises((ValueError, OSError)):
        f.coordination_lock(tmp_path, relative)


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux configuration mode protection')
@pytest.mark.parametrize('relative', ['config/unknown.lock', 'config/server.yaml'])
def test_lock_classification_leaves_data_and_unknown_locks_private(tmp_path, relative):
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.host = SimpleNamespace(home=tmp_path)
    proof.saved_record = lambda *args: {}
    path = tmp_path / relative
    path.parent.mkdir(mode=0o700)
    path.write_bytes(b'configuration')
    path.chmod(0o664)
    with pytest.raises(ValueError, match='private and ordinary'):
        proof.protected_maintenance()


def test_continuation_shell_command_is_not_replayed(tmp_path):
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.path = tmp_path / 'maintenance.json'
    proof.record = {'case': f.MAINTENANCE_CONTINUATION, 'actions': {}}
    proof.host = SimpleNamespace(command=lambda identity: (False, None))
    proof.shell_command = lambda identity: (True, {'receipt': None})
    proof.api = lambda *a, **kw: pytest.fail('No shell-owned replay')
    with pytest.raises(RuntimeError, match='never replay'):
        proof.action('change-after-preview', 'appearance.preferences.update', {})
    assert not proof.path.exists()
    assert all(f.maintenance_next_id(step) != f.maintenance_id(step) for step in f.MAINTENANCE_NEXT)


@pytest.fixture
def maintenance_continuation_subject(tmp_path, monkeypatch, maintenance_request):
    import copy
    import sqlite3
    from contextlib import closing
    from amplifier_web import application_generations, consumer_installation, consumer_setup_operations
    from amplifier_web.notifications import Notifications
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.root = tmp_path / 'installation'
    home = proof.root / 'app'
    (home / 'config/auth').mkdir(mode=0o700, parents=True)
    for name in ('server.yaml', 'auth/session-secret'):
        path = home / 'config' / name
        path.write_bytes(b'unchanged private fixture identity'); path.chmod(0o600)
    proof.value = maintenance_request
    proof.client = f.maintenance_id('client')
    proof.host = f.proof_api().Host.__new__(f.proof_api().Host)
    proof.host.home = home
    controls = {'settings': {'suggestedMessages': True, 'suggestedMessagesRevision': 1},
        'updates': {'phase': 'installed'}, 'management': {'phase': 'ready', 'operation': 'notifications.save'},
        'managementResults': {f.maintenance_id('notifications-seed'): {'phase': 'ready', 'error': None}},
        'maintenance': None}
    original = {'actions': {step: {'id': f.maintenance_id(step), 'action': action, 'status': 'accepted',
                 'receipt': {'accepted': True, 'result': step}} for step, action in f.MAINTENANCE_SEEDS.items()},
        'effects': {'attach-client': {'status': 'completed', 'result': {
            'clientId': proof.client, 'hostIdentity': 'data-id', 'hostInstanceId': 'appservice-instance',
            'historyScope': 'history'}}}}
    cached = {'fingerprint': 'exact bound original fingerprint', 'includeState': False,
              'receipt': original['actions']['appearance-seed']['receipt']}
    saved_receipts = {step: [step not in {'appearance-seed', 'read-before-seed'},
        copy.deepcopy(row['receipt']) if step not in {'appearance-seed', 'read-before-seed'} else None]
        for step, row in original['actions'].items()}
    with sqlite3.connect(home / 'app.sqlite3') as db:
        db.executescript('CREATE TABLE commands(id TEXT PRIMARY KEY, receipt TEXT);'
            'CREATE TABLE shell_records(kind TEXT, id TEXT, value TEXT);'
            'CREATE TABLE client_views(id TEXT, value TEXT);'
            'CREATE TABLE state_records(kind TEXT, id TEXT, value TEXT);')
        for step, row in original['actions'].items():
            if step not in {'appearance-seed', 'read-before-seed'}:
                db.execute('INSERT INTO commands VALUES(?,?)', (row['id'], json.dumps(saved_receipts[step][1])))
        db.execute('INSERT INTO shell_records VALUES(?,?,?)', ('command', f.maintenance_id('appearance-seed'), json.dumps(cached)))
        client = {'drafts': {f.maintenance_id('held-chat'): 'Keep this private maintenance draft unsent.'}}
        profile = {'revision': 1, 'values': {'scheme': 'dark', 'density': 'compact', 'accent': '#123456'}}
        db.execute('INSERT INTO client_views VALUES(?,?)', (proof.client, json.dumps(client)))
        db.execute('INSERT INTO shell_records VALUES(?,?,?)', ('preferences', 'shared-reference-v2', json.dumps(profile)))
        for name, value in controls.items():
            db.execute('INSERT INTO state_records VALUES(?,?,?)', ('global', name, json.dumps({'present': True, 'value': value})))
    sessions = {sid: {'id': sid, 'status': 'stopped', 'interruptionRevision': 1}
                for sid in (*f.ORIGINAL_CHATS, f.maintenance_id('held-chat'))}
    proof.host.session = lambda identity: sessions[identity]
    health = {'instanceId': 'listener-instance', 'dataIdentity': 'data-id', 'version': '0.141.44', 'revision': f.MAINTENANCE_SOURCE}
    service = {'MainPID': '469', 'ActiveState': 'active', 'InvocationID': 'original-service-invocation'}
    installed, operation = {'phase': 'complete', 'source': f.MAINTENANCE_SOURCE}, {'id': 'original', 'phase': 'ready'}
    seen = {'health': copy.deepcopy(health), 'service': copy.deepcopy(service),
        'installed': copy.deepcopy(installed), 'operation': copy.deepcopy(operation), 'newCommands': {},
        'originalCommandReceipts': saved_receipts,
        **copy.deepcopy(controls), 'currentSettings': copy.deepcopy(controls['settings']),
        'notificationPreferences': Notifications(home).read(), 'tls': f.proof_api().tls_material(home),
        'serverSha256': f.proof_api().digest((home / 'config/server.yaml').read_bytes()),
        'browserIdentity': f.proof_api().digest((home / 'config/auth/session-secret').read_bytes()),
        'sessions': copy.deepcopy(sessions), 'ownedClientView': client,
        'ownedAppearance': [{'value': profile}], 'oldLedgers': {}}
    for row in original['actions'].values():
        row['receipt'] = {**row['receipt'], 'hostInstanceId': 'appservice-instance', 'stateRevision': 182}
    proof.continuation = {'original': original, 'observation': seen, 'appearance': {'record': copy.deepcopy(cached)},
                          'request': {'output': str(tmp_path / 'original-output')}}
    original_output = Path(proof.continuation['request']['output'])
    original_output.mkdir(mode=0o700)
    f.proof_api().write(original_output / 'maintenance.json', original)
    f.MAINTENANCE_ORIGINAL_HASHES['original'] = f.proof_api().digest((original_output / 'maintenance.json').read_bytes())
    proof.host.http = lambda method, path: copy.deepcopy(controls)
    proof.record = {'case': f.MAINTENANCE_CONTINUATION, 'actions': {}, 'effects': {}}
    proof.output = tmp_path / 'new-output'; proof.path = proof.output / 'maintenance.json'
    proof.health = lambda selected: health
    proof.require_idle = lambda: None
    observer_checks = []
    monkeypatch.setattr(f, 'require_no_maintenance_observer', lambda port: observer_checks.append(port))
    monkeypatch.setattr(f, 'service_state', lambda: service)
    monkeypatch.setattr(consumer_installation, 'record', lambda home: installed)
    monkeypatch.setattr(consumer_setup_operations, 'read', lambda path: operation)
    monkeypatch.setattr(application_generations, 'binding_bytes', lambda home: None)
    def update(table, key, value):
        with sqlite3.connect(home / 'app.sqlite3') as db:
            if table == 'global':
                db.execute('UPDATE state_records SET value=? WHERE kind=? AND id=?',
                    (json.dumps({'present': True, 'value': value}), 'global', key))
            elif table == 'shell':
                db.execute('INSERT INTO shell_records VALUES(?,?,?)', ('command', key, json.dumps(value)))
            elif table == 'commands':
                db.execute('INSERT OR REPLACE INTO commands VALUES(?,?)', (key, json.dumps(value)))
            else:
                db.execute('UPDATE client_views SET value=? WHERE id=?', (json.dumps(value), proof.client))
    return SimpleNamespace(f=f, proof=proof, seen=seen, health=health, service=service, installed=installed,
        operation=operation, sessions=sessions, update=update, observer_checks=observer_checks)


@pytest.mark.skipif(sys.platform != 'linux', reason='The continuation guards native Linux installed owners')
def test_maintenance_continuation_uses_both_actual_command_stores_and_nondurable_read(maintenance_continuation_subject):
    s = maintenance_continuation_subject
    s.proof.require_continuation()
    assert s.proof.host.command(s.f.maintenance_id('appearance-seed')) == (False, None)
    assert s.proof.shell_command(s.f.maintenance_id('appearance-seed'))[0]
    assert s.proof.host.command(s.f.maintenance_id('read-before-seed')) == (False, None)
    assert s.observer_checks == [18873]
    assert not s.proof.output.exists()


@pytest.mark.skipif(sys.platform != 'linux', reason='The continuation guards native Linux installed owners')
@pytest.mark.parametrize('changed', ['health', 'service', 'installation', 'operation', 'client', 'preferences',
    'controls', 'original-receipt', 'shell-receipt', 'read-became-durable', 'future-command', 'future-shell',
    'old-future-command', 'chat', 'recovery', 'repair-result', 'server', 'browser', 'ledger'])
def test_maintenance_continuation_refuses_changed_original_before_effects(maintenance_continuation_subject, changed):
    s = maintenance_continuation_subject
    if changed == 'health': s.health['instanceId'] = 'successor'
    elif changed == 'service': s.service['InvocationID'] = 'successor'
    elif changed == 'installation': s.installed['source'] = 'other'
    elif changed == 'operation': s.operation['id'] = 'other'
    elif changed == 'client': s.update('client', None, {'drafts': {}})
    elif changed == 'preferences': s.update('global', 'settings', {'suggestedMessages': False})
    elif changed == 'controls': s.update('global', 'management', {'phase': 'working'})
    elif changed == 'original-receipt': s.update('commands', s.f.maintenance_id('held-input'), None)
    elif changed == 'shell-receipt': s.proof.continuation['appearance']['record']['fingerprint'] = 'different'
    elif changed == 'read-became-durable': s.update('commands', s.f.maintenance_id('read-before-seed'), {})
    elif changed == 'future-command': s.update('commands', s.f.maintenance_next_id('apply-once'), {})
    elif changed == 'old-future-command': s.update('commands', s.f.maintenance_id('preview-stale'), {})
    elif changed == 'future-shell': s.update('shell', s.f.maintenance_next_id('change-after-preview'), {})
    elif changed == 'chat': s.sessions[s.f.ORIGINAL_CHATS[0]]['interruptionRevision'] = 2
    elif changed == 'recovery': s.proof.retention = lambda: {'operations': {}}
    elif changed == 'repair-result':
        root = Path(s.proof.continuation['request']['output'])
        (root / 'repair-once-result.json').write_text('{}')
    elif changed == 'ledger':
        (Path(s.proof.continuation['request']['output']) / 'maintenance.json').write_text('{}')
    elif changed in ('server', 'browser'):
        target = 'server.yaml' if changed == 'server' else 'auth/session-secret'
        (s.proof.host.home / 'config' / target).write_bytes(b'changed')
    with pytest.raises(ValueError):
        s.proof.require_continuation()
    assert not s.proof.output.exists()
    assert not s.observer_checks


@pytest.mark.skipif(sys.platform != 'linux', reason='The continuation guards native Linux installed owners')
def test_maintenance_continuation_reaches_snapshot_without_seed_attach_or_start(maintenance_continuation_subject, monkeypatch):
    import copy
    s = maintenance_continuation_subject
    original = copy.deepcopy(s.proof.continuation['original'])
    for name in ('attach', 'seed', 'start', 'action'):
        monkeypatch.setattr(s.proof, name, lambda *a, **kw: pytest.fail('No earlier effect replay'))
    class Listener:
        def __init__(self, **kwargs): pass
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def require_no_inference(self): pass
    monkeypatch.setattr(s.f, 'NoInference', Listener)
    class SnapshotReached(Exception): pass
    monkeypatch.setattr(s.proof, 'protected_maintenance', lambda: (_ for _ in ()).throw(SnapshotReached()))
    with pytest.raises(SnapshotReached):
        s.proof.run()
    assert s.proof.continuation['original'] == original
    assert s.proof.record['actions'] == s.proof.record['effects'] == {}


@pytest.fixture
def continuation_evidence(maintenance_request, monkeypatch):
    import copy
    import hashlib
    f = public_fixture()
    value = maintenance_request
    original = {'case': f.MAINTENANCE_CASE, 'requestDigest': f.proof_api().digest(value),
        'status': 'failed-or-unknown', 'errorType': 'ValueError',
        'error': 'An owned proof or identity file is not private and ordinary.',
        'actions': {step: {'id': f.maintenance_id(step), 'action': action,
            'status': 'accepted', 'receipt': {'accepted': True}} for step, action in f.MAINTENANCE_SEEDS.items()},
        'effects': {'attach-client': {'status': 'completed', 'result': {'clientId': f.maintenance_id('client')}}}}
    original['actions']['notifications-seed']['terminal'] = {'phase': 'ready', 'error': None}
    records = {'request': copy.deepcopy(value), 'original': original,
        'terminal': {'exitCode': 1, 'stdoutBytes': 0},
        'observation': {'originalRecord': copy.deepcopy(original), 'activeMaintenanceProcesses': [],
                        'recoveryStateExists': False, 'maintenance': None}, 'appearance': {'record': {}}}
    descriptor = {'schemaVersion': 1, 'case': f.MAINTENANCE_CONTINUATION,
        'output': value['home'] + '/' + f.MAINTENANCE_CONTINUATION, 'fixtureHashes': value['fixtureHashes'].copy()}
    directory = Path(f.__file__).resolve().parent
    paths = {'request': Path(value['home']) / 'maintenance-014144-fixtures/maintenance-request.json',
        'original': Path(value['output']) / 'maintenance.json', 'terminal': directory / 'maintenance-run-terminal.json',
        'observation': directory / 'maintenance-resume-readonly.json',
        'appearance': directory / 'maintenance-appearance-seed-shell-command.json'}
    raw = {}
    def seal():
        for name, path in paths.items():
            raw[path] = json.dumps(records[name], sort_keys=True).encode()
            digest = hashlib.sha256(raw[path]).hexdigest()
            f.MAINTENANCE_ORIGINAL_HASHES[name] = digest
            descriptor[name] = {'path': str(path), 'sha256': digest}
    seal()
    monkeypatch.setattr(f.proof_api(), 'read', lambda path, **kwargs: raw[path])
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **kw: pytest.fail('No evidence or output writes'))
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('No process'))
    return f, value, descriptor, records, raw, seal


def test_continuation_evidence_binds_exact_original_and_only_corrected_fixture(continuation_evidence):
    f, value, descriptor, records, _, _ = continuation_evidence
    descriptor['fixtureHashes']['consumer_systemd_install.py'] = 'f'*64
    assert f.maintenance_continuation_records(value, descriptor) == records
    assert value['fixtureHashes']['consumer_systemd_install.py'] == 'e'*64


@pytest.mark.parametrize('changed', ['path', 'digest', 'bytes', 'output', 'companion', 'request',
    'original-unknown', 'partial-effect', 'seed-issued', 'notifications-unknown', 'later-reset', 'observer',
    'exit-unknown', 'original-snapshot', 'original-digest'])
def test_continuation_evidence_never_infers_failed_boundary(continuation_evidence, changed):
    f, value, descriptor, records, raw, seal = continuation_evidence
    if changed == 'path': descriptor['original']['path'] += '.other'
    elif changed == 'digest': descriptor['original']['sha256'] = '0'*64
    elif changed == 'bytes': raw[Path(descriptor['original']['path'])] += b'\n'
    elif changed == 'output': descriptor['output'] = value['output']
    elif changed == 'companion': descriptor['fixtureHashes']['consumer_api_model.py'] = 'f'*64
    else:
        if changed == 'request': records['request']['port'] += 1
        elif changed == 'original-unknown': records['original']['errorType'] = 'TimeoutError'
        elif changed == 'partial-effect': records['original']['effects']['attach-client']['status'] = 'issued'
        elif changed == 'seed-issued': records['original']['actions']['appearance-seed']['status'] = 'issued'
        elif changed == 'notifications-unknown': records['original']['actions']['notifications-seed']['terminal'] = {'phase': 'error'}
        elif changed == 'later-reset': records['observation']['maintenance'] = {'operationId': 'some-reset'}
        elif changed == 'observer': records['observation']['activeMaintenanceProcesses'] = [123]
        elif changed == 'exit-unknown': records['terminal']['exitCode'] = None
        elif changed == 'original-snapshot': records['original']['protected'] = {}
        elif changed == 'original-digest': records['original']['requestDigest'] = '0'*64
        seal()
    with pytest.raises(ValueError):
        f.maintenance_continuation_records(value, descriptor)


@pytest.mark.skipif(sys.platform != 'linux', reason='Native Linux process/listener admission')
@pytest.mark.parametrize('survivor', ['observer', 'listener'])
def test_continuation_refuses_surviving_observer_or_listener(tmp_path, monkeypatch, survivor):
    f = public_fixture()
    process = tmp_path / '99999999'
    process.mkdir()
    (process / 'cmdline').write_bytes(b'python\0/owned/consumer_systemd_install.py\0--installed-maintenance\0original\0')
    original_iterdir = Path.iterdir
    monkeypatch.setattr(Path, 'iterdir', lambda path: iter([process] if survivor == 'observer' else [])
                        if path == Path('/proc') else original_iterdir(path))
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        with pytest.raises(ValueError if survivor == 'observer' else OSError):
            f.require_no_maintenance_observer(listener.getsockname()[1])


def test_reset_snapshot_waits_for_original_retention_writer_completion(monkeypatch):
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    observed = []
    def original_owner(kind, identity):
        observed.append((kind, identity))
        return {'phase': 'ready', 'operationId': 'original', **(
            {'resetRetention': {'cleanupComplete': True}} if len(observed) > 1 else {})}
    proof.saved_record = original_owner
    def snapshot():
        assert len(observed) > 1, 'A durable SQLite result alone is not private-writer completion'
        return {'operations': {'original': {'state': 'successful', 'coverage': 'preferences', 'preferenceEffect': 'committed'}}}
    proof.retention = snapshot
    monkeypatch.setattr(f.time, 'sleep', lambda delay: None)
    assert proof.committed_reset(None)[0] == 'original'
    assert observed == [('global', 'maintenance')]*2


@pytest.mark.skipif(sys.platform != 'linux', reason='The assigned installed fixture uses Linux process birth and pipe selectors')
@pytest.mark.parametrize('mode', ['cancel', 'stale', 'confirm', 'changed-offer'])
def test_maintenance_real_pipes_use_original_plan_once_and_retain_terminal(tmp_path, monkeypatch, mode):
    import os
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.output = tmp_path; proof.path = tmp_path / 'maintenance.json'
    proof.record = {'actions': {}, 'effects': {}}
    proof.host = SimpleNamespace(home=tmp_path / 'app')
    proof.require_idle = lambda: None
    proof.require_preserved = lambda *a: None
    plan = repair_plan()
    if mode == 'changed-offer':
        plan['version'] = '0.141.45'
    original_popen = subprocess.Popen
    children = []
    def launch(command, **kwargs):
        assert command[:6] == [sys.executable, '-B', '-I', '-m', 'amplifier_web.consumer_online', '--repair']
        assert '--confirm-pipe' in command and '--yes' not in command
        script = '''import json, os, sys
from pathlib import Path
plan = json.loads(sys.argv[1]); destination = Path(sys.argv[2])
print(json.dumps(plan), flush=True)
raw = sys.stdin.readline()
decision = json.loads(raw) if raw else {'decision':'cancel'}
if decision.get('token') != plan['token'] and decision['decision'] != 'cancel':
    result = {'ok':False, 'status':'failed', 'failurePhase':'confirm'}; code = 1
elif decision['decision'] == 'cancel':
    result = {'ok':True, 'status':'cancelled'}; code = 2
else:
    result = {'ok':True, 'status':'installed', 'canStart':True, 'channel':'recommended',
        'release':{'version':'0.141.44', 'revision':sys.argv[3]}}; code = 0
fd = os.open(destination, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as stream: json.dump(result, stream)
print(json.dumps({'schemaVersion':1, 'event':'result', 'result':result}), flush=True)
sys.exit(code)
'''
        child = original_popen([sys.executable, '-I', '-c', script, json.dumps(plan),
                               command[-1], f.MAINTENANCE_SOURCE], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(subprocess, 'Popen', launch)
    try:
        if mode == 'changed-offer':
            with pytest.raises(ValueError, match='offer changed'):
                proof.repair('repair', 'confirm', preserved={})
            effect = proof.record['effects']['repair']
            assert effect['status'] == 'refused-offer' and 'decisionIssued' not in effect
            assert effect['exitCode'] == 2
        else:
            token, result = proof.repair('repair', mode, stale_token='b'*32 if mode == 'stale' else None, preserved={})
            assert token == plan['token']
            assert proof.record['effects']['repair']['status'] == 'completed'
            with pytest.raises(ValueError, match='already exists'):
                proof.repair('repair', mode, preserved={})
        assert len(children) == 1 and children[0].poll() is not None
        assert proof.record['effects']['repair']['terminal'] is True
    finally:
        for process in children:
            if process.poll() is None:
                process.kill(); process.communicate(timeout=5)  # This test child only, never installed Repair.


# Exact nonsecret diagnostic receipt shapes from the original installed44 seed.
# Persisted owners and compact HTTP delivery are deliberately separate inputs.
ACTUAL_MAINTENANCE_RECEIPTS = json.loads(r'''[
{"step":"appearance-seed","saved":{"accepted":true,"effects":[],"result":{"activated":false,"revision":1,"scope":"shared","status":"saved","stored":true,"undoId":"50b79cf988d742899ea4394f8406e85e"}},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","result":{"activated":false,"revision":1,"scope":"shared","status":"saved","stored":true,"undoId":"50b79cf988d742899ea4394f8406e85e"},"stateRevision":180}},
{"step":"held-chat","saved":{"accepted":true,"effects":[],"result":{"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb"},"revision":175,"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb"},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","result":{"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb"},"revision":175,"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb","stateRevision":175}},
{"step":"held-draft","saved":{"accepted":true,"effects":[],"revision":180},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","revision":180,"stateRevision":180}},
{"step":"held-input","saved":{"accepted":true,"delivery":"queued","effects":[],"inputId":"082ec4a0-6785-52c4-b8d0-8280fb836f89","result":{"queuedMessages":{"items":[{"attachments":[],"canSendNow":true,"configuration":{"bundle":"work","selection":{"instance":"installed-014142-to-014143","model":"gpt-4.1-mini"}},"createdAt":1796320652.8331156,"id":"082ec4a0-6785-52c4-b8d0-8280fb836f89","text":"Keep this new maintenance input held."}],"revision":2,"status":"held"},"revision":2},"revision":179,"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb"},"delivered":{"accepted":true,"delivery":"queued","effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","inputId":"082ec4a0-6785-52c4-b8d0-8280fb836f89","result":{"queuedMessages":{"items":[{"attachments":[],"canSendNow":true,"configuration":{"bundle":"work","selection":{"instance":"installed-014142-to-014143","model":"gpt-4.1-mini"}},"createdAt":1796320652.8331156,"id":"082ec4a0-6785-52c4-b8d0-8280fb836f89","text":"Keep this new maintenance input held."}],"revision":2,"status":"held"},"revision":2},"revision":179,"sessionId":"a54465a3-a534-54ca-8fbd-d1550df013cb","stateRevision":179}},
{"step":"held-naming","saved":{"accepted":true,"effects":[],"result":{"automatic":false,"status":"idle"},"revision":176},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","result":{"automatic":false,"status":"idle"},"revision":176,"stateRevision":176}},
{"step":"held-stop","saved":{"accepted":true,"effects":[],"revision":177},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","revision":177,"stateRevision":177}},
{"step":"notifications-seed","saved":{"accepted":true,"effects":[],"operationId":"c6549301-0d02-58b2-8d80-b3990b83de72","revision":182},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","operationId":"c6549301-0d02-58b2-8d80-b3990b83de72","revision":182,"stateRevision":182}},
{"step":"suggestions-seed","saved":{"accepted":true,"effects":[],"result":{"scope":"installation-owner","settings":{"suggestedMessages":true,"suggestedMessagesRevision":1}},"revision":181},"delivered":{"accepted":true,"effects":[],"hostInstanceId":"50cc4000-ad51-47d2-a57d-d9cd77622f92","result":{"scope":"installation-owner","settings":{"suggestedMessages":true,"suggestedMessagesRevision":1}},"revision":181,"stateRevision":181}}
]''')


@pytest.mark.skipif(sys.platform != 'linux', reason='Both actual receipt owners are checked through the read-only installed guard')
@pytest.mark.parametrize('row', ACTUAL_MAINTENANCE_RECEIPTS, ids=lambda row: row['step'])
def test_continuation_accepts_actual_persisted_owner_and_compact_http_shapes(maintenance_continuation_subject, row):
    import copy
    import sqlite3
    s = maintenance_continuation_subject
    original = s.proof.continuation['original']
    step = row['step']; identity = s.f.maintenance_id(step)
    attached = original['effects']['attach-client']['result']
    attached['hostInstanceId'] = row['delivered']['hostInstanceId']
    # Keep all other receipts in the same original authenticated app scope.
    for action in original['actions'].values():
        action['receipt']['hostInstanceId'] = attached['hostInstanceId']
    original['actions'][step]['receipt'] = copy.deepcopy(row['delivered'])
    if step == 'appearance-seed':
        cached = s.proof.continuation['appearance']['record']
        cached['receipt'] = copy.deepcopy(row['saved'])
        with sqlite3.connect(s.proof.host.home / 'app.sqlite3') as db:
            db.execute("UPDATE shell_records SET value=? WHERE kind='command' AND id=?", (json.dumps(cached), identity))
    else:
        s.seen['originalCommandReceipts'][step] = [True, copy.deepcopy(row['saved'])]
        s.update('commands', identity, row['saved'])
    path = Path(s.proof.continuation['request']['output']) / 'maintenance.json'
    s.f.proof_api().write(path, original)
    s.f.MAINTENANCE_ORIGINAL_HASHES['original'] = s.f.proof_api().digest(path.read_bytes())
    assert row['saved'] != row['delivered']
    s.proof.require_continuation()
    assert not s.proof.output.exists()


@pytest.mark.parametrize('row', ACTUAL_MAINTENANCE_RECEIPTS, ids=lambda row: row['step'])
@pytest.mark.parametrize('change', ['owner-field', 'extra-field', 'different-host', 'missing-revision', 'boolean-revision'])
def test_actual_receipt_projection_rejects_changes_without_dropping_fields(row, change):
    import copy
    f = public_fixture()
    delivered = copy.deepcopy(row['delivered'])
    host = delivered['hostInstanceId']
    assert f.maintenance_receipt_matches(row['saved'], delivered, host)
    if change == 'owner-field': delivered['accepted'] = False
    elif change == 'extra-field': delivered['ignored'] = 'not transport metadata'
    elif change == 'different-host': delivered['hostInstanceId'] = 'successor'
    elif change == 'missing-revision': del delivered['stateRevision']
    else: delivered['stateRevision'] = True
    assert not f.maintenance_receipt_matches(row['saved'], delivered, host)


@pytest.fixture
def repair_consumption(tmp_path, monkeypatch):
    import copy
    from amplifier_web import consumer_installation, consumer_setup_operations
    f = public_fixture()
    proof = f.InstalledMaintenance.__new__(f.InstalledMaintenance)
    proof.root = Path('/home/lifecycle42/Installed Amplifier 014142')
    proof.output = tmp_path
    proof.path = tmp_path / 'new-fixture-ledger.json'
    proof.host = SimpleNamespace(home=proof.root / 'app')
    # Actual retained pre/post settings from the completed installed44 Repair.
    previous = '2721c21f0fda41f6be3ef699a9c9542d'
    replacement = 'dbaef7c553754e638daae5ea551af329'
    before_settings = {'bundle': 'work', 'fallbackVoice': 'gpt-realtime-2.1', 'fallbackVoiceName': '',
        'preferredVoice': 'gpt-live-1', 'updates': {'autoCheck': False, 'autoInstall': False,
        'channel': 'recommended', 'channelSetupOperation': previous, 'intervalHours': 4},
        'voiceInterruptions': True, 'voiceName': 'marin',
        'workspace': '/home/lifecycle42/Installed Amplifier 014142/workspace', 'workspaces': {}}
    settings = copy.deepcopy(before_settings)
    settings['updates']['channelSetupOperation'] = replacement
    settings.update(suggestedMessages=False, suggestedMessagesRevision=2)
    selected = {'id': replacement, 'root': str(proof.root)}
    result = {'ok': True, 'status': 'installed', 'canStart': True, 'channel': 'recommended',
        'root': str(proof.root), 'home': str(proof.host.home), 'operation': selected,
        'version': '0.141.44', 'revision': f.MAINTENANCE_SOURCE,
        'release': {'version': '0.141.44', 'revision': f.MAINTENANCE_SOURCE}}
    result_path = tmp_path / 'repair-once-result.json'
    f.proof_api().write(result_path, result)
    proof.record = {'effects': {'repair-once': {'status': 'completed', 'terminal': True, 'exitCode': 0,
        'result': result, 'resultFile': str(result_path)}}, 'repairOperation': selected,
        'repairChannelSetupBefore': previous}
    installed = {'root': str(proof.root), 'home': str(proof.host.home),
        'version': '0.141.44', 'revision': f.MAINTENANCE_SOURCE}
    operation = {'id': replacement, 'root': str(proof.root), 'home': str(proof.host.home),
        'phase': 'installed', 'releaseChannel': 'recommended',
        'version': '0.141.44', 'revision': f.MAINTENANCE_SOURCE}
    # Exercise the real canonical _setup_choice projection from these exact
    # private owner records, without an installation or any service effects.
    monkeypatch.setattr(consumer_installation, 'record', lambda home, **kwargs: installed)
    monkeypatch.setattr(consumer_setup_operations, 'read', lambda path: operation)
    original_exists = Path.exists
    monkeypatch.setattr(Path, 'exists', lambda path: True if path in {
        proof.host.home / consumer_installation.BINDING, proof.root / consumer_setup_operations.RECORD}
        else original_exists(path))
    proof.saved_record = lambda kind, identity: copy.deepcopy(settings)
    before = {'settings': f.proof_api().digest(before_settings), 'chats': {'original': 'unchanged'},
              'config': {'tls': 'unchanged'}, 'ownedDraft': 'Keep this private maintenance draft unsent.'}
    current = copy.deepcopy(before)
    def protection():
        filtered = {key: value for key, value in settings.items()
                    if key not in ('suggestedMessages', 'suggestedMessagesRevision')}
        return {**current, 'settings': f.proof_api().digest(filtered)}
    proof.protected_maintenance = protection
    return SimpleNamespace(f=f, proof=proof, before=before, current=current, settings=settings,
        previous=previous, replacement=replacement, result=result, result_path=result_path,
        installed=installed, operation=operation)


@pytest.mark.skipif(sys.platform != 'linux', reason='Installed Linux Repair private result and canonical setup choice')
def test_external_repair_accepts_only_exact_consumed_setup_choice(repair_consumption):
    s = repair_consumption
    s.proof.require_preserved(s.before, 'external-repair')
    receipt = s.proof.record['preservation'][-1]['setupChannelConsumption']
    assert receipt == {'previous': s.previous, 'current': s.replacement, 'channel': 'recommended',
        'previousSettingsSha256': s.before['settings'],
        'currentSettingsSha256': s.proof.protected_maintenance()['settings']}
    assert receipt['previousSettingsSha256'] != receipt['currentSettingsSha256']
    assert s.settings['updates']['channelSetupOperation'] == s.replacement


@pytest.mark.parametrize('change', ['other-preference', 'other-update-preference', 'channel', 'wrong-marker',
    'wrong-previous', 'unknown-result', 'result-file', 'wrong-operation', 'starting-operation',
    'operation-channel', 'operation-source', 'operation-home', 'installed-root', 'result-home', 'other-scope'])
@pytest.mark.skipif(sys.platform != 'linux', reason='Installed Linux Repair private result and canonical setup choice')
def test_external_repair_does_not_generalize_its_one_allowed_setting_change(repair_consumption, change):
    s = repair_consumption
    if change == 'other-preference': s.settings['voiceName'] = 'different'
    elif change == 'other-update-preference': s.settings['updates']['autoInstall'] = True
    elif change == 'channel': s.settings['updates']['channel'] = 'preview'
    elif change == 'wrong-marker': s.settings['updates']['channelSetupOperation'] = 'a'*32
    elif change == 'wrong-previous': s.proof.record['repairChannelSetupBefore'] = 'a'*32
    elif change == 'unknown-result': s.proof.record['effects']['repair-once']['terminal'] = False
    elif change == 'result-file': s.result_path.write_text('{}')
    elif change == 'wrong-operation': s.operation['id'] = 'a'*32
    elif change == 'starting-operation': s.operation['phase'] = 'starting'
    elif change == 'operation-channel': s.operation['releaseChannel'] = 'preview'
    elif change == 'operation-source': s.operation['revision'] = 'a'*40
    elif change == 'operation-home': s.operation['home'] += '-different'
    elif change == 'installed-root': s.installed['root'] += '-different'
    elif change == 'result-home': s.result['home'] += '-different'
    else: s.current['chats']['original'] = 'changed'
    with pytest.raises(ValueError):
        s.proof.require_preserved(s.before, 'external-repair')
    assert not s.proof.record.get('preservation')


@pytest.mark.parametrize('phase', ['abandoned-preview', 'stale-no-effect', 'reset-completed',
    'normal-restart-result', 'repair-cancel-before-decision', 'repair-stale-decision-before-decision',
    'repair-once-before-decision'])
@pytest.mark.skipif(sys.platform != 'linux', reason='Installed Linux Repair private result and canonical setup choice')
def test_setup_consumption_stays_strict_before_completed_repair(repair_consumption, phase):
    s = repair_consumption
    with pytest.raises(ValueError, match='Independent state changed'):
        s.proof.require_preserved(s.before, phase)
    assert s.proof.record['preservationFailure']['changedOwners'] == ['settings']
    s.settings['updates']['channelSetupOperation'] = s.previous
    s.proof.require_preserved(s.before, phase)
    assert 'setupChannelConsumption' not in s.proof.record['preservation'][-1]
