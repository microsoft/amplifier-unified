"""Explicit cross-repository qualification; requires Context maintenance diagnostics.

Run with the exact selected Context source and tests on PYTHONPATH. This mounts
the real Context module and carries its status through Worker.command, the host
runtime transport owner and the authenticated public API. No provider request
or application worker process is started by this fixture.
"""
import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_module_context_managed.settled_maintenance import schedule
from amplifier_web.server import create_app
from test_context_continuity import mount
from test_context_maintenance import mounted


@pytest.mark.asyncio
async def test_public_read_reports_real_active_count_then_failure_without_turn(tmp_path, monkeypatch, authenticated_client):
    original = [{"role": "user", "content": "Retain the actual task"}]
    for i in range(24):
        original.extend([{"role": "assistant", "content": "", "tool_calls": [
            {"id": str(i), "name": "read", "arguments": {}}]},
            {"role": "tool", "tool_call_id": str(i), "content": "evidence" * 100}])
    coordinator, model, adapter, _, _ = await mount(tmp_path / 'context', original,
        context_config={"engine": "boundary", "durable_checkpoints": True,
                        "foreground_continuation": True, "archive_recovery": True,
                        "max_tokens": 6000, "summarize_trigger": .2,
                        "compaction_schedule": "after_turn"})
    model.name, model.default_model = "fixture", "model-a"
    await adapter.preserve(original)
    entered, release = asyncio.Event(), asyncio.Event()
    error = RuntimeError("PRIVATE-REQUEST-DETAIL")
    error.context_count_unavailable = False
    count_id = "f17d2b46-86b0-46f9-8edc-cb1f0ce2c19f"
    error.count_failure = {"category": "request_error", "httpStatus": 400, "count_id": count_id}
    async def count(view):
        entered.set()
        await release.wait()
        raise error
    manager, worker, row, _ = mounted(monkeypatch)
    # The owner below is in-process protocol qualification, not OS process lifecycle.
    manager.close = AsyncMock()
    app = await create_app(tmp_path / 'app', preload_providers=False, workspace=tmp_path,
        runtime=manager, voice=False, background_work=False, background_updates=False)
    client = await authenticated_client(app)
    sid = (await app['service'].dispatch('session.create', {}))['sessionId']
    app['service']._session(sid, hydrate=False)['interruptionRevision'] = 7
    manager.workers[sid] = manager.workers.pop('s')
    worker.session = SimpleNamespace(coordinator=coordinator)
    before = copy.deepcopy(coordinator.session_state)
    context = coordinator.context
    context._maintenance_requested = True
    assert schedule(context, model, count, [], waiting=True)
    task = context._maintenance_task
    async def read():
        response = await client.post('/api/actions', json={"action": "context.maintenance.status", "args": {"sessionId": sid}})
        assert response.status == 200, await response.text()
        return (await response.json())['result']
    try:
        await asyncio.wait_for(entered.wait(), 2)
        async with worker.command_lock:
            active = await read()
        assert active['maintenance']['active']['phase'] == 'counting' and not task.done()
        release.set()
        assert await asyncio.gather(task, return_exceptions=True) == [error]
        failed = await read()
        attempt = failed['maintenance']['lastAttempt']
        assert attempt['failure'] == {'kind': 'count_unavailable', 'category': 'request_error',
                                      'statusCode': 400, 'countId': count_id}
        assert attempt['countCalls'] == 1 and attempt['paidCalls'] == 0
        assert coordinator.session_state == before and await context.get_messages() == original
        assert worker.stop_revision == 7 and not row['pending'] and not row['inflight']
        model.complete.assert_not_awaited()
        worker.runtime.submit.assert_not_awaited()
        assert context.export_checkpoint({"provider": "fixture", "model": "model-a"}) is None
    finally:
        release.set()
        context.cancel_settled_compaction()
        await asyncio.gather(task, return_exceptions=True)
