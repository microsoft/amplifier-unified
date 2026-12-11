import asyncio
import copy
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_module_tool_mcp.tasks import TaskHandle

from test_mcp_interactions import scope, payload
from test_smart_tools import manager
from amplifier_web.errors import AppError


async def task(manager, status="working", detail=None):
    active = await scope(manager)
    active.pending, active.inputs, active.responses = None, {}, {}
    handle = TaskHandle("handle", "one", "wire-task", "namespace", 1, status, None, 5, detail=detail)
    active.connection.export_task = lambda *a, **k: {"taskId": "wire-task", "context": "one"}
    await manager.tasks.project(active, handle)
    return active, handle


async def test_initial_completed_task_keeps_original_error_result(manager):
    result = {"content": [{"type": "text", "text": "tool declined"}], "isError": True}
    active, _ = await task(manager, "completed", {"taskId": "wire-task", "status": "completed", "result": result})
    assert manager.operation("one")["status"] == "completed"
    assert manager.operation("one")["result"] == result


async def test_cancel_ack_is_not_terminal_and_later_completion_is_legal(manager):
    active, handle = await task(manager)
    active.connection.task_cancel = AsyncMock(return_value=replace(handle, cancellation_requested=True))
    reply = await manager.tasks.execute("taskCancel", {"operationId": "one", "expectedRevision": active.revision})
    assert reply["task"]["cancelRequested"] is True
    assert reply["task"]["status"] == "working"
    assert manager.operation("one")["status"] == "running"
    active.connection.task_get = AsyncMock(return_value=replace(handle, cancellation_requested=True,
        status="completed", detail={"result": {"content": [], "isError": False}}))
    await manager.tasks.execute("taskGet", {"operationId": "one"})
    assert manager.operation("one")["status"] == "completed"
    assert active.connection.task_cancel.await_count == 1


async def test_task_input_same_key_reuses_control_and_ack_is_not_completion(manager):
    request = {"method": "elicitation/create", "params": {"mode": "form", "message": "Value",
        "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}}}}
    active, handle = await task(manager, "input_required", {"inputRequests": {"same": request}})
    original = copy.deepcopy(active.operation["pendingInput"])
    await manager.tasks.project(active, handle)
    assert active.operation["pendingInput"]["id"] == original["id"]
    await manager.interactions.respond("one", "browser", payload(active, content={"name": "private"}))
    active.connection.task_update = AsyncMock(return_value=replace(handle, update_requested=True))
    await manager.tasks.execute("taskUpdate", {"operationId": "one", "expectedRevision": active.revision})
    assert active.operation["task"]["status"] == "input_required"
    assert active.operation["task"]["updateRequested"] is True
    assert active.operation["pendingInput"]["status"] == "submitted"
    assert active.operation["continuation"]["status"] == "input_required"
    with pytest.raises(AppError, match="Answer"):
        await manager.tasks.execute("taskUpdate", {"operationId": "one", "expectedRevision": active.revision})
    assert active.connection.task_update.await_count == 1


async def test_stale_revision_refuses_task_mutation(manager):
    active, handle = await task(manager)
    active.connection.task_cancel = AsyncMock()
    with pytest.raises(AppError, match="changed"):
        await manager.tasks.execute("taskCancel", {"operationId": "one", "expectedRevision": active.revision - 1})
    active.connection.task_cancel.assert_not_called()


async def test_partial_task_inputs_submit_each_key_once_and_never_claim_ack_completion(manager):
    request = {"method": "elicitation/create", "params": {"mode": "form", "message": "Value",
        "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}}}}
    active, handle = await task(manager, "input_required", {"inputRequests": {"A": request, "B": request}})
    active.connection.task_update = AsyncMock(return_value=replace(handle, update_requested=True))
    identities = {row["public"]["id"] for row in active.inputs.values()}
    for wire_id in ("A", "B"):
        item = next(row for row in active.inputs.values() if row["wireId"] == wire_id)["public"]
        await manager.interactions.respond("one", "browser", {
            "requestId": "answer-" + wire_id, "inputId": item["id"], "revision": item["revision"],
            "action": "accept", "content": {"name": wire_id}})
        assert active.operation["continuation"]["status"] == "ready"
        await manager.tasks.execute("taskUpdate", {"operationId": "one", "expectedRevision": active.revision})
        assert active.operation["continuation"]["status"] == "input_required"
        assert active.operation["task"]["status"] == "input_required"
        assert set(active.connection.task_update.await_args.args[1]) == {wire_id}
    saved = json.loads(manager.service.db.execute(
        "SELECT value FROM smart_tool_task_bindings WHERE id='one'").fetchone()[0])
    assert saved["task"]["submitted"] == ["A", "B"]
    assert {row["public"]["status"] for row in active.inputs.values()} == {"submitted"}
    assert not active.responses
    assert set(active.operation["task"]["submittedInputIds"]) == identities
    await manager.tasks.project(active, replace(handle, detail={"inputRequests": {}}))
    assert active.operation["pendingInputs"] == []
    assert set(active.operation["task"]["submittedInputIds"]) == identities


async def test_input_required_continuation_to_task_does_not_reacquire_same_lock(manager):
    from amplifier_module_tool_mcp.interaction import InvocationResult
    active = await scope(manager)
    await manager.interactions.respond("one", "browser", payload(active, content={"name": "ok"}))
    handle = TaskHandle("handle", "one", "wire-task", "namespace", 1, "working", None, 5)
    active.connection.export_task = lambda *a, **k: {"taskId": "wire-task", "context": "one"}
    active.connection.resume = AsyncMock(return_value=InvocationResult("task", "invoke-one", "one", 2, task=handle))
    active.connection.task_get = AsyncMock(return_value=handle)
    result = await asyncio.wait_for(manager.interactions.resume(
        {"operationId": "one", "expectedRevision": active.revision}), 1)
    assert result["status"] == "running"
    assert active.operation["task"]["status"] == "working"
    active.connection.task_get.assert_awaited_once()


async def test_update_rechecks_revision_after_waiting_for_response_lock(manager):
    request = {"method": "elicitation/create", "params": {"mode": "form", "message": "Value",
        "requestedSchema": {"type": "object", "properties": {"name": {"type": "string"}}}}}
    active, handle = await task(manager, "input_required", {"inputRequests": {"A": request}})
    active.responses["A"] = {"action": "accept", "content": {"name": "old"}}
    active.connection.task_update = AsyncMock()
    await active.lock.acquire()
    update = asyncio.create_task(manager.tasks.execute(
        "taskUpdate", {"operationId": "one", "expectedRevision": active.revision}))
    await asyncio.sleep(0)
    active.revision += 1
    active.lock.release()
    with pytest.raises(AppError, match="changed"):
        await update
    active.connection.task_update.assert_not_awaited()
    assert active.responses
    assert not active.operation["task"]["outcomeUnknown"]


async def test_stale_notification_cannot_replace_newer_terminal_projection(manager):
    active, old = await task(manager)
    terminal = replace(old, revision=2, status="completed", detail={"result": {"content": []}})
    await manager.tasks.project(active, terminal)
    await manager.tasks.project(active, old)
    assert active.operation["task"]["status"] == "completed"
    assert manager.tasks.handles["one"] is terminal
    manager.interactions.active.pop("one")
    with pytest.raises(AppError):
        await manager.tasks.project(active, replace(terminal, revision=3))


async def test_removed_task_url_input_receipt_never_reopens_old_url(manager):
    request = {"method": "elicitation/create", "params": {"mode": "url", "message": "Private step",
                                                        "url": "https://example.test/private"}}
    active, handle = await task(manager, "input_required", {"inputRequests": {"A": request, "B": request}})
    data = payload(active, action="open")
    assert (await manager.interactions.respond("one", "browser", data))["url"]
    await manager.tasks.project(active, replace(handle, revision=2, detail={"inputRequests": {"B": request}}))
    reply = await manager.interactions.respond("one", "browser", data)
    assert "url" not in reply and reply["input"]["status"] == "expired"