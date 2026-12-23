"""A complete payload joins the existing guarded replacement/recovery owner."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest

from amplifier_web import app_updates, application_generations as generations, consumer_updates
from amplifier_web.updates import work_paused
from test_app_features import managed
from test_app_promotion_recovery import promoted


@pytest.mark.parametrize('readable', [True, False])
async def test_consumer_probe_failure_leaves_old_selection_without_rollback(promoted, monkeypatch, readable):
    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    delivery = {'url': f"{app_updates.SOURCE}/releases/download/v{record['version']}/amplifier-unified-{record['version']}-linux-aarch64.zip",
                'sha256': '1'*64, 'manifestSha256': '2'*64, 'target': 'linux-aarch64'}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    graph = copy.deepcopy(record['componentGraph'])
    for row in graph: row.pop('delivery', None)
    record['componentGraph'] = graph
    record['componentDigest'] = app_updates.components.digest(graph)
    marker.write_text(json.dumps(record))
    python = folder / 'payload/python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.touch()
    runtime = SimpleNamespace(folder=folder/'payload', python=python, environment=lambda: {'FIXTURE_CONSUMER_PROBE':'1'})
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args, **kwargs: runtime)
    async def read(*args): return graph
    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    monkeypatch.setattr(generations, 'can_read_candidate', AsyncMock(return_value=readable))
    if not readable:
        with pytest.raises(ValueError, match='launcher cannot select'):
            await app_updates.activate(manager)
        assert not promoted.probe_calls
        assert generations.active(manager.home) is None
        assert not manager.service.state['updates'].get('pendingReplacement')
        promoted.restart.assert_not_awaited()
        return
    await app_updates.activate(manager)
    assert generations.active(manager.home) is None
    assert not work_paused(promoted.service.state)
    assert manager.service.state['updates']['phase'] == 'error'
    assert 'No application was replaced' in manager.service.state['updates']['detail']
    assert promoted.probe_calls == [python]
    promoted.restart.assert_not_awaited()
    assert not any('install' in args and not options.get('env',{}).get('UV_TOOL_DIR')
                   for args,options in promoted.calls)


async def test_activate_consumer_selected_runtime_runs_off_event_loop_with_live_health(promoted, monkeypatch):
    import asyncio
    import threading
    from aiohttp import web, ClientSession, ClientTimeout
    from test_update_readiness import HeldOwner, listener

    manager = promoted.manager
    pending = manager.service.state['updates']['pendingApp']
    folder = generations.directory(manager.home, pending['revision'], pending['generation'])
    marker = folder / 'validated.json'
    record = json.loads(marker.read_text())
    record.pop('artifact', None)
    record.pop('installation', None)
    delivery = {'url': f"{app_updates.SOURCE}/releases/download/v{record['version']}/amplifier-unified-{record['version']}-linux-aarch64.zip",
                'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64'}
    record['consumerBundle'] = pending['consumerBundle'] = delivery
    graph = copy.deepcopy(record['componentGraph'])
    for row in graph:
        row.pop('delivery', None)
    record['componentGraph'] = graph
    record['componentDigest'] = app_updates.components.digest(graph)
    marker.write_text(json.dumps(record))
    python = folder / 'payload/python/bin/python3.13'
    python.parent.mkdir(parents=True)
    python.touch()
    runtime = SimpleNamespace(folder=folder / 'payload', python=python, environment=lambda: {'FIXTURE_CONSUMER_PROBE': '1'})

    loop_thread = threading.get_ident()
    held = HeldOwner(None, questions=1)
    observed = {}

    def slow_selected_runtime(target_folder, validated, *, check_cancelled=None, verify_files=True):
        observed['thread'] = threading.get_ident()
        observed['has_check_cancelled'] = callable(check_cancelled)
        observed['verify_files'] = verify_files
        held(None)
        return runtime

    monkeypatch.setattr(consumer_updates, 'selected_runtime', slow_selected_runtime)

    async def read(*args):
        return graph

    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    monkeypatch.setattr(generations, 'can_read_candidate', AsyncMock(return_value=False))

    service = SimpleNamespace()

    async def health(request):
        return web.json_response({'ok': True})

    runner, site, sock = await listener(SimpleNamespace(service=service), health)
    await site.start()
    task = asyncio.create_task(app_updates.activate(manager))
    try:
        await held.started(0)
        async with ClientSession(timeout=ClientTimeout(total=1)) as client:
            async with client.get(f'http://127.0.0.1:{service.port}/api/health') as response:
                assert response.status == 200 and (await response.json())['ok']
        held.go()
        with pytest.raises(ValueError, match='launcher cannot select'):
            await asyncio.wait_for(task, 5)
        assert observed['thread'] != loop_thread
        assert observed['has_check_cancelled'] is True
        assert observed['verify_files'] is True
        assert not any(held.on_loop)
    finally:
        held.go()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await runner.cleanup()
        sock.close()


async def test_stage_runs_cold_cache_runtime_checks_off_event_loop(managed, tmp_path, monkeypatch):
    import threading

    consumer_updates._observed_runtime.cache_clear()
    loop_thread = threading.get_ident()
    observed = {'installed_extras': [], 'running_runtime': [], 'installed_graph': []}

    def fake_extras():
        observed['installed_extras'].append(threading.get_ident())
        return []

    def fake_running_runtime(home=None):
        observed['running_runtime'].append(threading.get_ident())
        return SimpleNamespace(folder=tmp_path / 'payload', sha256='0' * 64)

    def fake_installed_graph():
        observed['installed_graph'].append(threading.get_ident())
        return [{'name': 'amplifier-core', 'version': '1.0.0'}]

    monkeypatch.setattr(app_updates, 'installed_extras', fake_extras)
    monkeypatch.setattr(consumer_updates, 'running_runtime', fake_running_runtime)
    monkeypatch.setattr(app_updates.components, 'installed_graph', fake_installed_graph)

    async def fail_download(*args, **kwargs):
        raise ValueError('stop after host-components')

    monkeypatch.setattr(consumer_updates, 'download', fail_download)

    revision = 'a' * 40
    version = '0.145.26'
    delivery = {
        'url': f'{app_updates.SOURCE}/releases/download/v{version}/amplifier-unified-{version}-linux-aarch64.zip',
        'sha256': '1' * 64, 'manifestSha256': '2' * 64, 'target': 'linux-aarch64',
    }
    manager = managed.manager
    manager.service.state['updates']['application'] = {
        'status': 'update', 'latest': f'v{version}', 'revision': revision,
        'canInstall': True, 'consumerBundle': delivery,
    }
    with pytest.raises(ValueError, match='stop after host-components'):
        await app_updates.stage(manager)

    for key, threads in observed.items():
        assert threads, f'{key} was not called'
        assert all(tid != loop_thread for tid in threads), f'{key} ran on the event loop'
