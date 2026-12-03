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
