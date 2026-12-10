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
    monkeypatch.setattr(consumer_updates, 'selected_runtime', lambda *args: runtime)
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
