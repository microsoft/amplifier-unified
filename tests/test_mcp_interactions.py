"""Host privacy/binding tests use the actual shared module result types."""
import asyncio
import copy
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from amplifier_module_tool_mcp.interaction import InvocationResult, PendingInput
from mcp import types

from amplifier_web.errors import AppError
from amplifier_web.mcp_interactions import Continuing, Interactions, external_url
from test_smart_tools import manager


async def scope(manager, identity="one", mode="form"):
    if not manager.state["servers"]:
        await manager.configure({"id": "peer", "name": "Peer", "transport": "streamable-http",
                                 "url": "http://127.0.0.1:18000/mcp"})
    connection = manager.connections.setdefault("peer", SimpleNamespace(close=AsyncMock(), source_binding="source-one"))
    operation = {"id": identity, "target": {"id": "peer", "sessionId": "chat"}, "origin": "ui",
                 "status": "running", "createdAt": time.time(), "updatedAt": time.time()}
    manager.state["operations"].append(operation)
    manager.persist_operation(operation)
    manager.service.clients = SimpleNamespace(records={
        "browser": {"kind": "web", "selectedSessionId": "chat"},
        "other": {"kind": "web", "selectedSessionId": "elsewhere"},
    })
    result = manager.interactions.bind(operation, connection, manager._server("peer"), "browser")
    params = (types.ElicitRequestFormParams(mode="form", message="Private form",
        requested_schema={"type": "object", "properties": {"name": {"type": "string"}},
                          "required": ["name"], "additionalProperties": False}) if mode == "form" else
        types.ElicitRequestURLParams(mode="url", message="Private external step",
                                    url="https://example.test/full?private=ABC#literal"))
    pending = PendingInput("opaque-local-" + identity, "invoke-" + identity, 1, identity,
                           {"wire-key": types.ElicitRequest(params=params)}, time.time() + 60, True)
    marker = await manager.interactions.accept(result, InvocationResult(
        "input_required", "invoke-" + identity, identity, 1, pending=pending))
    assert isinstance(marker, Continuing)
    return result


def payload(scope, action="accept", **extra):
    item = next(iter(scope.inputs.values()))["public"]
    return {"requestId": "response-one", "inputId": item["id"], "revision": item["revision"],
            "action": action, **extra}


async def test_form_private_validation_then_one_exact_submission(manager):
    active = await scope(manager)
    data = payload(active, content={"name": "private answer"})
    read = manager.interactions.private_read("one", "browser", data["inputId"], 1)
    assert read["input"]["requestedSchema"]["type"] == "object"
    first = await manager.interactions.respond("one", "browser", data)
    assert await manager.interactions.respond("one", "browser", data) == first
    assert len(active.responses) == 1
    assert active.responses["wire-key"] == {"action": "accept", "content": {"name": "private answer"}}
    persisted = json.dumps(manager.operation("one"))
    assert "private answer" not in persisted and "requestedSchema" not in persisted
    assert manager.operation("one")["continuation"]["status"] == "ready"
    with pytest.raises(AppError, match="already used"):
        await manager.interactions.respond("one", "browser", {**data, "content": {"name": "different"}})


@pytest.mark.parametrize("sent", [False, True])
async def test_original_invocation_error_reports_only_observed_handoff(manager, sent):
    from contextvars import ContextVar
    from amplifier_module_tool_mcp.schema import SchemaValidationError
    active = await scope(manager)
    manager.service.clients.current = ContextVar("test-browser", default="browser")
    async def invoke(*args, dispatch_status, **kwargs):
        dispatch_status.started = sent
        raise SchemaValidationError("PRIVATE-INPUT-or-URL-must-not-leak")
    active.connection.invoke = invoke
    with pytest.raises(AppError) as error:
        await manager.interactions.invoke("one", active.connection, "echo", {}, timeout=5)
    assert "PRIVATE" not in str(error.value)
    if sent:
        assert "unconfirmed" in str(error.value)
        assert manager.operation("one").get("requestState") != "not_sent"
    else:
        assert "schema validation" in str(error.value)
        assert error.value.code == "mcp_request_not_sent"
        assert error.value.receipt == {"operationId": "one", "requestState": "not_sent"}
        assert manager.operation("one")["requestState"] == "not_sent"
    assert not manager.interactions.active


async def test_form_validation_does_not_echo_private_values_or_consume_input(manager):
    active = await scope(manager)
    data = payload(active, content={"wrong": "NEVER ECHO"})
    with pytest.raises(AppError) as failure:
        await manager.interactions.respond("one", "browser", data)
    assert "NEVER ECHO" not in str(failure.value)
    assert not active.responses
    assert active.operation["pendingInput"]["status"] == "pending"


@pytest.mark.parametrize("decision,status", [("open", "opened"), ("decline", "declined"), ("cancel", "cancelled")])
async def test_url_consent_is_not_completion_or_http_fetch(manager, decision, status, monkeypatch):
    active = await scope(manager, mode="url")
    # No HTTP client participates in the broker's decision.
    import httpx
    monkeypatch.setattr(httpx.AsyncClient, "request", AsyncMock(side_effect=AssertionError("URL fetched")))
    data = payload(active, decision)
    response = await manager.interactions.respond("one", "browser", data)
    assert response["input"]["status"] == status
    assert response.get("url") == ("https://example.test/full?private=ABC#literal" if decision == "open" else None)
    assert active.operation["status"] == "running"
    assert "ABC" not in json.dumps(manager.operation("one"))
    assert active.responses["wire-key"] == {"action": "accept" if decision == "open" else decision}


@pytest.mark.parametrize("value", ["javascript:alert(1)", "file:///secret", "https://u:p@example.test", "https://example.test/\n"])
def test_external_url_rejects_unsafe_navigation(value):
    with pytest.raises(ValueError):
        external_url(value)


async def test_private_input_rejects_foreign_browser_and_replaced_account(manager):
    active = await scope(manager)
    data = payload(active, content={"name": "ok"})
    with pytest.raises(AppError):
        await manager.interactions.respond("one", "other", data)
    manager._server("peer")["accountBinding"] = {"issuer": "issuer", "subject": "new-principal"}
    with pytest.raises(AppError, match="account changed"):
        await manager.interactions.respond("one", "browser", data)
    assert not active.responses


async def test_two_continuations_interleave_and_resume_only_the_selected_round(manager):
    first, second = await scope(manager, "one"), await scope(manager, "two")
    connection = first.connection
    seen = []

    async def resume(identity, responses, *, context, dispatch_guard):
        dispatch_guard()
        seen.append((identity, context, copy.deepcopy(responses)))
        return InvocationResult("complete", "invoke-" + context, context, 2,
                                result={"content": [{"type": "text", "text": "done"}]})
    connection.resume = resume
    for current in (second, first):
        await manager.interactions.respond(current.operation["id"], "browser",
            payload(current, content={"name": current.operation["id"]}))
    await manager.interactions.resume({"operationId": "two", "expectedRevision": second.revision})
    assert seen == [("opaque-local-two", "two", {"wire-key": {"action": "accept", "content": {"name": "two"}}})]
    assert first.pending is not None
    with pytest.raises(AppError):
        await manager.interactions.resume({"operationId": "two", "expectedRevision": second.revision})
    assert len(seen) == 1


async def test_disconnect_expires_private_state_without_replaying(manager):
    active = await scope(manager, mode="url")
    await manager.interactions.disconnected(active.connection)
    assert not manager.interactions.active
    assert not active.inputs and not active.responses
    assert manager.operation("one")["status"] == "interrupted"
    assert manager.operation("one")["pendingInput"] is None


async def test_expired_input_does_not_send_or_accept(manager):
    active = await scope(manager)
    active.pending = SimpleNamespace(expires_at=0)
    with pytest.raises(AppError, match="expired"):
        await manager.interactions.respond("one", "browser", payload(active, content={"name": "late"}))
    assert not active.responses


async def test_private_server_error_cannot_reach_public_command_receipt(manager):
    active = await scope(manager)
    await manager.interactions.respond("one", "browser", payload(active, content={"name": "PRIVATE-VALUE"}))
    active.connection.resume = AsyncMock(side_effect=ValueError("Response rejected: PRIVATE-VALUE https://example.test/?secret=ABC"))
    await manager.command("smartTools.resume", {
        "operationId": "one", "expectedRevision": active.revision}, "resume")
    for identity in ("one", "resume"):
        record = json.dumps(manager.operation(identity))
        assert "PRIVATE-VALUE" not in record and "secret=ABC" not in record
    active.connection.resume.assert_awaited_once()


async def test_changed_module_source_refuses_private_url_and_response(manager):
    active = await scope(manager, mode="url")
    data = payload(active, action="open")
    active.connection.source_binding = "new-auth-state"
    with pytest.raises(AppError, match="authorization changed"):
        manager.interactions.private_read("one", "browser", data["inputId"], data["revision"])
    with pytest.raises(AppError, match="authorization changed"):
        await manager.interactions.respond("one", "browser", data)
    assert not active.responses


@pytest.mark.parametrize("sent", [False, True])
async def test_timeout_category_is_preserved_without_private_exception_text(manager, sent):
    active = await scope(manager)
    async def timeout(*args, dispatch_status, **kwargs):
        dispatch_status.started = sent
        raise TimeoutError("PRIVATE-VALUE https://example.test/?secret=ABC")
    active.connection.invoke = AsyncMock(side_effect=timeout)
    # This fixture has no current-browser ContextVar; the operation already
    # owns the interaction. Ordinary invocation may bind without a browser.
    manager.service.clients = None
    with pytest.raises(AppError, match="timed out") as error:
        await manager.interactions.invoke("one", active.connection, "echo", {}, timeout=.01)
    assert "PRIVATE-VALUE" not in str(error.value) and "secret=ABC" not in str(error.value)
    if sent:
        assert "outcome is unconfirmed" in str(error.value) and "not replayed" in str(error.value)
        active.connection.close.assert_awaited_once()
    else:
        assert "not sent" in str(error.value)
        assert error.value.receipt["requestState"] == "not_sent"
        active.connection.close.assert_not_awaited()
    active.connection.invoke.assert_awaited_once()
    assert "one" not in manager.interactions.active


async def test_dispatched_timeout_close_error_does_not_mask_sanitized_timeout(manager):
    active = await scope(manager)
    async def timeout(*args, dispatch_status, **kwargs):
        dispatch_status.started = True
        raise TimeoutError("PRIVATE-TIMEOUT-TEXT")
    active.connection.invoke = AsyncMock(side_effect=timeout)
    active.connection.close = AsyncMock(side_effect=RuntimeError("PRIVATE-CLOSE-TEXT"))
    manager.service.clients = None
    with pytest.raises(AppError, match="timed out") as error:
        await manager.interactions.invoke("one", active.connection, "echo", {}, timeout=.01)
    assert "PRIVATE-TIMEOUT-TEXT" not in str(error.value)
    assert "PRIVATE-CLOSE-TEXT" not in str(error.value)
    assert "outcome is unconfirmed" in str(error.value) and "not replayed" in str(error.value)
    active.connection.close.assert_awaited_once()
    assert "one" not in manager.interactions.active


async def test_resumed_agent_call_tool_error_records_failure_reason(manager):
    from amplifier_web.attention import snapshot

    active = await scope(manager)
    active.operation["action"] = "smartTools.call"
    active.operation["origin"] = "agent"
    await manager.interactions.respond("one", "browser", payload(active, content={"name": "answer"}))
    active.connection.resume = AsyncMock(return_value=InvocationResult(
        "complete", "invoke-one", "one", 2,
        result={"isError": True, "content": [{"type": "text", "text": "Tool rejected input"}]}))
    await manager.interactions.resume({"operationId": "one", "expectedRevision": active.revision})
    record = manager.operation("one")
    assert record["status"] == "failed"
    assert record["failureReason"] == "tool_error"
    assert [item for item in snapshot(manager.service.state)["items"] if item["page"] == "smart-tools"] == []