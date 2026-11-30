"""Task-owned native migration keeps original data and fences newer intent."""
from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace

import pytest

from amplifier_web import windows_consumer_adoption as adoption
from amplifier_web import windows_consumer_paths as locations, windows_consumer_payload as payload
from amplifier_web import windows_service as service, application_generations as generations
from amplifier_web import app_worker_qualification, consumer_updates, reset, deployment, tls
from tests.test_windows_consumer_upgrade import old_installation, unchanged
from tests.test_windows_packaged_host import payload as make_payload


@pytest.fixture
async def staged(old_installation, monkeypatch):
    t = old_installation
    root = t.root.parent / 'new-program'
    delivery = make_payload(root / 'host', '2.0.0', 'b' * 40)
    for name in ('uv/uv.exe', 'git/cmd/git.exe', 'bin/amplifier-unified.exe'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'MZ immutable helper')
    (root / 'temp').mkdir()
    receipt = {'schema': 2, 'kind': payload.KIND, 'version': '2.0.0', 'revision': 'b' * 40,
               'delivery': delivery, 'launcherSha256': hashlib.sha256((root / 'bin/amplifier-unified.exe').read_bytes()).hexdigest(),
               'uv': str(root / 'uv/uv.exe'), 'git': str(root / 'git/cmd/git.exe')}
    (root / payload.RECEIPT).write_text(json.dumps(receipt))
    monkeypatch.setattr(payload, 'installation', lambda root, receipt=None: (root, payload.read(root, receipt)))
    checked = await consumer_updates.qualify_runtime(payload.runtime(root))
    proof = {'schema': 2, 'receiptDigest': payload._digest(receipt),
             'installation': generations.bootstrap_identity(root / 'host/python'),
             'qualification': {**checked, 'consumerBundle': delivery, 'version': '2.0.0', 'revision': 'b' * 40}}
    (root / payload.QUALIFICATION).write_text(json.dumps(proof))
    state = {'sessions': [], 'stop': 'held', 'queueRevision': 7, 'configurationRevision': 2}
    monkeypatch.setattr(adoption, '_snapshot', lambda home, paths: deepcopy(state))
    monkeypatch.setattr(reset, 'repair_lock', lambda home: nullcontext())
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, **kwargs: {'port': 8942, 'public_origins': ['https://localhost:8942']})
    monkeypatch.setattr(tls, 'ca_fingerprint', lambda home: 'c' * 64)
    monkeypatch.setattr(tls, 'tls_ready', lambda home, config: True)
    monkeypatch.setattr(app_worker_qualification, 'prepared', lambda home: {'readiness': 'prepared', 'generation': 'old'})
    probes = []
    async def qualify(home, python, folder, selected):
        probes.append((home, python, folder, selected))
        return {'status': 'ready'}
    monkeypatch.setattr(app_worker_qualification, 'qualify', qualify)
    async def observe(root):
        value = payload.record(t.home)
        assert value['root'] == str(root)
        return {'ok': False, 'service': {'registered': True, 'ready': False}, 'network': {'origin': 'https://localhost:8942'}}
    monkeypatch.setattr(payload, 'observe_installed', observe)
    return SimpleNamespace(old=t, root=root, receipt=receipt, state=state, probes=probes)


async def prepare(t):
    discovery = adoption.discover(t.root)
    assert discovery['kind'] == 'script', discovery
    return await adoption.prepare(t.root, discovery['selection'], delivery=t.receipt['delivery'],
        revision=t.receipt['revision'], version=t.receipt['version'], target='windows-x86_64', startup=False)


async def test_external_data_activation_and_rollback_preserve_original(staged):
    t = staged
    result = await prepare(t)
    assert result['status'] == 'prepared' and len(t.probes) == 1
    assert t.old.task == t.old.original_task
    assert not (t.old.home / locations.BINDING).exists()
    active = await adoption.activate(result['operation'])
    assert active['status'] == 'installed' and active['canStart'] is True
    selected = payload.record(t.old.home)
    assert selected['root'] == str(t.root) and selected['home'] == str(t.old.home)
    _, task = service._read(t.old.home)
    assert task.data_dir == t.old.spec.data_dir
    assert task.workspace == t.old.spec.workspace and task.state_home == t.old.spec.state_home
    assert task.launch_roots == t.old.spec.launch_roots and task.registration_id == t.old.spec.registration_id
    assert task.python == str(t.root / 'host/python/pythonw.exe')
    assert payload.bootstrap(task.python, t.old.home) == t.root / 'host/python'
    assert payload.bootstrap_python(t.root / 'host/python', t.old.home) == t.root / 'host/python/python.exe'
    unchanged(t.old)
    await adoption.rollback(result['operation'])
    assert t.old.task == t.old.original_task and not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


@pytest.mark.parametrize('key,value', [('stop', 'resumed'), ('queueRevision', 8), ('configurationRevision', 3)])
async def test_newer_intent_after_preparation_prevents_cutover(staged, key, value):
    t = staged
    result = await prepare(t)
    t.state[key] = value
    with pytest.raises(ValueError, match='changed'):
        await adoption.activate(result['operation'])
    assert t.old.task == t.old.original_task and not (t.old.home / locations.BINDING).exists()
    unchanged(t.old)


async def test_newer_intent_during_probe_publishes_no_operation(staged, monkeypatch):
    t = staged
    async def changed(*args):
        t.state['queueRevision'] += 1
        return {'status': 'ready'}
    monkeypatch.setattr(app_worker_qualification, 'qualify', changed)
    with pytest.raises(ValueError, match='changed'):
        await prepare(t)
    assert not (t.root / adoption.OPERATION).exists() and t.old.task == t.old.original_task
    unchanged(t.old)


@pytest.mark.parametrize('operation', ['remove', 'create'])
async def test_registration_failure_restores_exact_task(staged, operation):
    t = staged
    result = await prepare(t)
    t.old.fault[operation] = True
    with pytest.raises(RuntimeError, match='injected'):
        await adoption.activate(result['operation'])
    assert t.old.task == t.old.original_task
    assert json.loads((t.root / payload.RECEIPT).read_bytes()) == t.receipt
    assert (await adoption.observe(result['operation']))['status'] == 'waiting'
    unchanged(t.old)


async def test_interrupted_removal_has_explicit_recovery(staged, monkeypatch):
    t = staged
    result = await prepare(t)
    original = adoption._set
    def interrupted(root, name, expected, content):
        if name == locations.BINDING:
            raise KeyboardInterrupt()
        return original(root, name, expected, content)
    monkeypatch.setattr(adoption, '_set', interrupted)
    with pytest.raises(KeyboardInterrupt):
        await adoption.activate(result['operation'])
    assert t.old.task == {'exists': False}
    assert (await adoption.observe(result['operation']))['status'] == 'unknown'
    monkeypatch.setattr(adoption, '_set', original)
    await adoption.rollback(result['operation'])
    assert t.old.task == t.old.original_task
    unchanged(t.old)


async def test_running_task_is_not_adopted(staged):
    t = staged
    t.old.task.update(instances=1, state=4)
    assert adoption.discover(t.root)['kind'] == 'blocked'
    assert not (t.root / adoption.OPERATION).exists() and set(t.old.calls) == {'query'}


@pytest.mark.parametrize('origin', ['https://127.0.0.1:8942', 'https://arcade:8942'])
async def test_saved_secure_address_is_preserved(staged, monkeypatch, origin):
    monkeypatch.setattr(deployment, 'load_server_config', lambda home, **kwargs: {
        'port': 8942, 'public_origins': [origin]})
    discovery = adoption.discover(staged.root)
    assert discovery['kind'] == 'script'
    assert discovery['selection']['network']['origin'] == origin
    assert discovery['selection']['network']['port'] == 8942


async def test_private_binding_cannot_be_redirected(staged):
    t = staged
    result = await prepare(t)
    await adoption.activate(result['operation'])
    path = t.old.home / locations.BINDING
    value = json.loads(path.read_bytes())
    value['identitySha256'] = '0' * 64
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match='another'):
        payload.record(t.old.home)
    unchanged(t.old)


async def test_passive_observation_keeps_service_stopped_and_start_is_not_replayed(staged, monkeypatch):
    t = staged
    selected = adoption.discover(t.root)['selection']
    prepared = await adoption.prepare(t.root, selected, delivery=t.receipt['delivery'],
        revision=t.receipt['revision'], version=t.receipt['version'], target='windows-x86_64')
    calls = []
    def uncertain(name, home):
        calls.append((name, home))
        raise RuntimeError('lost start result')
    monkeypatch.setattr(service, 'command', uncertain)
    active = await adoption.activate(prepared['operation'])
    assert active['status'] == 'installed' and active['canStart']
    assert (await adoption.observe(prepared['operation']))['operation'] == prepared['operation']
    assert calls == []
    result = await adoption.request({'schemaVersion': 1, 'action': 'start', 'operation': prepared['operation']})
    assert result['status'] == 'unknown' and result['operation'] == prepared['operation']
    assert len(calls) == 1
    assert (await adoption.start(prepared['operation']))['status'] == 'unknown'
    assert (await adoption.activate(prepared['operation']))['status'] == 'unknown'
    assert len(calls) == 1
    unchanged(t.old)
