"""A complete payload joins the existing guarded replacement/recovery owner."""
import copy
import json
from pathlib import Path
from types import SimpleNamespace

from amplifier_web import app_updates, application_generations as generations, consumer_updates
from amplifier_web.updates import work_paused
from test_app_features import managed
from test_app_promotion_recovery import promoted


async def test_consumer_replacement_probe_failure_uses_existing_verified_rollback(promoted, monkeypatch):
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
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args: runtime)
    async def read(*args): return graph
    monkeypatch.setattr(consumer_updates, 'read_graph', read)
    await app_updates.activate(manager)
    assert generations.active(manager.home) is None
    assert not work_paused(promoted.service.state)
    assert manager.service.state['updates']['phase'] == 'error'
    assert 'restored' in manager.service.state['updates']['detail'].lower()
    assert promoted.probe_calls == [python, promoted.old_python]
    promoted.restart.assert_not_awaited()
    assert not any('install' in args and not options.get('env',{}).get('UV_TOOL_DIR')
                   for args,options in promoted.calls)
