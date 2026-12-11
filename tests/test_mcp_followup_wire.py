"""Actual SDK-to-peer calls, not direct invocation of the peer handler."""
import asyncio
from pathlib import Path
import sys
from contextvars import ContextVar
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from test_smart_tools import manager
from fixtures.mcp_followup_server import Peer, http


@pytest.fixture(params=["stdio", "streamable-http"])
async def connected(manager, request):
    async with peer_connection(manager, request.param) as value:
        yield value


@pytest.fixture(params=["stdio", "streamable-http"])
async def extended_connected(manager, request):
    async with peer_connection(manager, request.param, extended=True) as value:
        yield value


@asynccontextmanager
async def peer_connection(manager, transport, *, extended=False):
    runner = None
    if transport == "stdio":
        config = {"command": sys.executable, "args": [
            str(Path(__file__).parent / "fixtures/mcp_followup_server.py"), *(["--extended"] if extended else [])]}
    else:
        runner, port = await http(Peer("streamable-http", extended=extended))
        config = {"transport": "streamable-http", "url": f"http://127.0.0.1:{port}/mcp"}
    try:
        await manager.configure({"id": "peer", "name": "Followup peer", **config})
        await manager.connect("peer")
        yield manager, transport
    finally:
        await manager.disconnect("peer")
        if runner:
            await runner.cleanup()


async def test_actual_wire_echo_and_deferred_input(connected):
    manager, transport = connected
    result = await manager.command("smartTools.call", {"id": "peer", "name": "echo",
        "arguments": {"marker": "native-probe"}, "sessionId": "chat"}, "echo")
    assert result["structuredContent"] == {"marker": "native-probe", "transport": transport}
    result = await manager.command("smartTools.call", {"id": "peer", "name": "form",
        "arguments": {}, "sessionId": "chat"}, "form")
    assert result == {"operationId": "form", "status": "input_required"}
    operation = manager.operation("form")
    assert operation["status"] == "running"
    assert operation["pendingInput"]["mode"] == "form"
    assert "requestedSchema" not in str(operation)


async def test_actual_wire_task_cancel_remains_cooperative(connected):
    manager, _ = connected
    await manager.command("smartTools.call", {"id": "peer", "name": "task", "arguments": {},
        "sessionId": "chat", "task": True}, "task")
    operation = manager.operation("task")
    assert operation["task"]["status"] == "working"
    reply = await manager.tasks.execute("taskCancel", {"operationId": "task", "expectedRevision": operation["revision"]})
    assert reply["task"]["status"] == "working"
    assert reply["task"]["cancelRequested"]
    await manager.tasks.execute("taskGet", {"operationId": "task"})
    assert manager.operation("task")["task"]["status"] == "completed"


async def test_actual_wire_independent_event_streams_and_no_payload_execution(connected):
    manager, _ = connected
    await manager.events.discover({"id": "peer"})
    for identity in ("first", "second"):
        await manager.events.start({"id": "peer", "sessionId": "chat", "name": "changed",
                                    "arguments": {}, "mode": "push"}, identity)
    for _ in range(100):
        rows = manager.state["subscriptions"]
        if all(row["events"] for row in rows):
            break
        await asyncio.sleep(.02)
    assert [len(row["events"]) for row in rows] == [1, 1]
    await manager.events.cancel({"subscriptionId": "first", "expectedRevision": rows[0]["revision"]})
    assert rows[0]["status"] == "closed" and rows[1]["status"] == "active"
    assert not manager.state["operations"]


def browser(manager):
    current = ContextVar("fixture_browser", default="browser")
    manager.service.clients = SimpleNamespace(current=current, records={
        "browser": {"kind": "web", "selectedSessionId": "chat"}})


async def answer(manager, identity, wire_key, request_id):
    scope = manager.interactions.active[identity]
    item = next(value["public"] for value in scope.inputs.values() if value["wireId"] == wire_key)
    return await manager.interactions.respond(identity, "browser", {
        "requestId": request_id, "inputId": item["id"], "revision": item["revision"],
        "action": "accept", "content": {"value": "private fixture value"}})


async def test_actual_wire_mrtr_can_transition_into_server_owned_task(connected):
    manager, _ = connected
    browser(manager)
    await manager.command("smartTools.call", {"id": "peer", "name": "task-after-form",
        "arguments": {}, "sessionId": "chat", "task": True}, "transition")
    await answer(manager, "transition", "input", "form-answer")
    operation = manager.operation("transition")
    await asyncio.wait_for(manager.interactions.resume(
        {"operationId": "transition", "expectedRevision": operation["revision"]}), 3)
    assert manager.operation("transition")["task"]["status"] == "working"
    assert manager.operation("transition")["pendingInput"] is None


async def test_actual_wire_partial_task_batches_keep_ids_and_never_replay(connected):
    manager, _ = connected
    browser(manager)
    await manager.command("smartTools.call", {"id": "peer", "name": "task-partial",
        "arguments": {}, "sessionId": "chat", "task": True}, "partial")
    await manager.tasks.execute("taskGet", {"operationId": "partial"})
    scope = manager.interactions.active["partial"]
    identities = {key: value["public"]["id"] for key, value in
                  ((row["wireId"], row) for row in scope.inputs.values())}
    for key in ("A", "B"):
        await answer(manager, "partial", key, "answer-" + key)
        assert manager.operation("partial")["continuation"]["status"] == "ready"
        await manager.tasks.execute("taskUpdate", {
            "operationId": "partial", "expectedRevision": scope.revision})
        await manager.tasks.execute("taskGet", {"operationId": "partial"})
        operation = manager.operation("partial")
        assert operation["task"]["status"] == "input_required"
        assert operation["continuation"]["status"] == "input_required"
        assert identities == {row["wireId"]: row["public"]["id"] for row in scope.inputs.values()}
    assert {row["public"]["status"] for row in scope.inputs.values()} == {"submitted"}


async def test_actual_wire_disconnect_interrupts_poll_observation(connected):
    manager, _ = connected
    await manager.events.discover({"id": "peer"})
    await manager.events.start({"id": "peer", "sessionId": "chat", "name": "changed",
                                "arguments": {}, "mode": "poll"}, "poll")
    row = manager.state["subscriptions"][0]
    await manager.disconnect("peer")
    if manager.events.watchers:
        await asyncio.gather(*manager.events.watchers, return_exceptions=True)
    assert row["status"] == "interrupted" and row["gap"] is True
    assert "poll" not in manager.events.streams


async def observed(predicate, *, diagnostic=None):
    async def wait():
        while not predicate():
            await asyncio.sleep(.02)
    try:
        await asyncio.wait_for(wait(), 8)
    except TimeoutError:
        if diagnostic is not None:
            pytest.fail(f"Expected observation did not arrive: {diagnostic()!r}")
        raise


@pytest.mark.parametrize("name,status", [
    ("task-cancelled", "cancelled"), ("task-failed", "failed"), ("task-tool-error", "completed"),
])
async def test_extended_wire_terminal_tasks_keep_ack_and_outcome_distinct(extended_connected, name, status):
    manager, _ = extended_connected
    await manager.command("smartTools.call", {"id": "peer", "name": name, "arguments": {},
        "sessionId": "chat", "task": True}, "terminal")
    operation = manager.operation("terminal")
    assert operation["task"]["status"] == "working"
    if name == "task-cancelled":
        await manager.tasks.execute("taskCancel", {
            "operationId": "terminal", "expectedRevision": operation["revision"]})
        assert manager.operation("terminal")["task"]["status"] == "working"
    await manager.tasks.execute("taskGet", {"operationId": "terminal"})
    # operation() returns a detached retained receipt, never a live view.
    operation = manager.operation("terminal")
    assert operation["task"]["status"] == operation["status"] == status
    if name == "task-tool-error":
        assert operation["result"]["isError"] is True
    elif name == "task-failed":
        assert operation["error"]


async def test_extended_wire_task_notifications_finish_without_polling(extended_connected):
    manager, _ = extended_connected
    await manager.command("smartTools.call", {"id": "peer", "name": "task-notify", "arguments": {},
        "sessionId": "chat", "task": True}, "notified")
    operation = manager.operation("notified")
    await manager.tasks.subscribe({"operationId": "notified", "expectedRevision": operation["revision"]})
    await observed(lambda: manager.operation("notified")["task"]["status"] == "completed",
                   diagnostic=lambda: manager.operation("notified"))
    operation = manager.operation("notified")
    assert operation["result"]["isError"] is False
    assert operation["task"]["following"] is True


async def test_extended_wire_core_catalog_and_resource_notifications(extended_connected):
    manager, _ = extended_connected
    await manager.events.start({"id": "peer", "sessionId": "chat", "mode": "listen",
        "notifications": {"toolsListChanged": True, "resourcesListChanged": True,
                          "promptsListChanged": True, "eventsListChanged": True,
                          "resourceSubscriptions": ["skill://fixture/demo/data.bin"]}}, "catalog")
    row = manager.state["subscriptions"][0]
    await manager.command("smartTools.call", {"id": "peer", "name": "notify-catalog",
                                             "arguments": {}, "sessionId": "chat"}, "notify")
    await observed(lambda: len(row["events"]) == 5)
    assert {event["method"] for event in row["events"]} == {
        "notifications/tools/list_changed", "notifications/resources/list_changed",
        "notifications/prompts/list_changed", "notifications/events/list_changed",
        "notifications/resources/updated"}
    update = next(event for event in row["events"] if event["method"] == "notifications/resources/updated")
    assert update["params"]["uri"] == "skill://fixture/demo/data.bin"


async def test_default_wire_refuses_unadvertised_list_changes(connected):
    from amplifier_module_tool_mcp.skills_transport import UnsupportedExtension
    manager, _ = connected
    with pytest.raises(UnsupportedExtension, match="listChanged"):
        await manager.events.start({"id": "peer", "mode": "listen",
                                    "notifications": {"toolsListChanged": True}}, "not-advertised")
    assert manager.state["subscriptions"][0]["status"] == "failed"
    assert not manager.events.streams


async def test_extended_wire_poll_gap_has_more_and_duplicate_delivery(extended_connected):
    manager, _ = extended_connected
    await manager.events.discover({"id": "peer"})
    await manager.events.start({"id": "peer", "sessionId": "chat", "name": "poll-gap",
                                "arguments": {}, "mode": "poll"}, "poll-gap")
    row = manager.state["subscriptions"][0]
    connection = manager.connections["peer"]
    await observed(lambda: len(row["events"]) == 2, diagnostic=lambda: {
        "status": row["status"], "eventCount": len(row["events"]), "cursor": row.get("cursor"),
        "gap": row["gap"], "error": row.get("error"), "catalogEpoch": connection.catalog_epoch,
        "cachedEventNames": sorted(connection._events_catalog),
    })
    assert row["gap"] is True
    assert {event["eventId"] for event in row["events"]} == {"event-one", "event-two"}
    snapshots = [state["smartTools"]["subscriptions"][0] for state in manager.service.published
                 if state["smartTools"].get("subscriptions")]
    assert any(snapshot.get("hasMore") is True and snapshot["gap"] for snapshot in snapshots)
    assert not row["hasMore"]


@pytest.mark.parametrize("action", ["cancel", "reconnect"])
@pytest.mark.parametrize("mode,name", [("push", "push-sequence"), ("poll", "poll-gap")])
async def test_observation_control_intent_survives_later_wire_delivery(
        extended_connected, monkeypatch, action, mode, name):
    from amplifier_web.errors import AppError
    manager, _ = extended_connected
    await manager.events.discover({"id": "peer"})
    await manager.events.start({"id": "peer", "name": name, "mode": mode}, "changing")
    row = next(row for row in manager.state["subscriptions"] if row["id"] == "changing")
    intent = {"subscriptionId": row["id"], "expectedRevision": row["revision"]}
    rendered_at = row["updatedAt"]
    await manager.events.start({"id": "peer", "name": "push-gap", "mode": "push"}, "independent")
    independent = next(row for row in manager.state["subscriptions"] if row["id"] == "independent")
    await observed(lambda: len(row["events"]) == 2 and row["updatedAt"] != rendered_at)
    if mode == "push":
        await observed(lambda: row.get("heartbeatAt") is not None)
    assert row["revision"] == intent["expectedRevision"]
    snapshots = [s["smartTools"]["subscriptions"] for s in manager.service.published]
    assert any(any(r["id"] == "changing" and len(r["events"]) == 2 for r in rows) for rows in snapshots)
    if action == "cancel":
        result = await manager.events.cancel(intent)
        assert result == {"subscriptionId": "changing", "status": "closed"}
    else:
        original_connection = manager._connection
        reads = 0
        async def after_more_data(identity):
            nonlocal reads
            connection = await original_connection(identity)
            reads += 1
            if reads == 1:
                updated_at = row["updatedAt"]
                await observed(lambda: row["updatedAt"] != updated_at)
            return connection
        # Exercise the existing await BETWEEN reconnect's initial guard and
        # closing the old stream; no fresh revision or automatic retry is used.
        monkeypatch.setattr(manager, "_connection", after_more_data)
        result = await manager.events.reconnect(intent, "successor")
        assert result["subscriptionId"] == "successor" and result["status"] == "active"
        successor = next(r for r in manager.state["subscriptions"] if r["id"] == "successor")
        assert successor["gap"] is row["gap"]
    assert row["status"] == "closed" and row["revision"] > intent["expectedRevision"]
    assert independent["status"] == "active"
    # Actual lifecycle change still invalidates the old command. It cannot
    # close another stream, including the explicit reconnect's successor.
    with pytest.raises(AppError, match="observation changed"):
        await manager.events.cancel(intent)
    assert independent["status"] == "active"
    if action == "reconnect":
        assert successor["status"] == "active"
    assert not manager.state["operations"]


@pytest.mark.parametrize("change", ["configuration", "account", "connection", "closed"])
async def test_cancel_still_checks_exact_observation_authority(manager, change):
    from unittest.mock import AsyncMock
    from amplifier_web.errors import AppError
    from amplifier_web.smart_tools import configuration_key
    server = {"id": "guarded", "name": "Guarded", "command": sys.executable, "args": []}
    manager.state["servers"].append(server)
    connection = object()
    manager.connections["guarded"] = connection
    stream = SimpleNamespace(close=AsyncMock())
    row = {"id": "guarded-stream", "serverId": "guarded", "configuration": configuration_key(server),
           "account": None, "status": "active", "revision": 1, "events": []}
    manager.state["subscriptions"].append(row)
    manager.events.streams[row["id"]] = (stream, row, connection)
    try:
        if change == "configuration":
            server["args"] = ["changed"]
        elif change == "account":
            server["accountBinding"] = {"issuer": "fixture", "subject": "another"}
        elif change == "connection":
            manager.connections["guarded"] = object()
        else:
            manager.closed = True
        with pytest.raises(AppError, match="connection or account changed"):
            await manager.events.cancel({"subscriptionId": row["id"], "expectedRevision": 1})
        stream.close.assert_not_awaited()
        assert row["status"] == "active" and row["revision"] == 1
    finally:
        manager.closed = False
        manager.events.streams.clear()
        manager.connections.pop("guarded", None)


async def test_reconnect_does_not_move_to_another_account_while_closing(manager, monkeypatch):
    from unittest.mock import AsyncMock
    from amplifier_web.errors import AppError
    from amplifier_web.smart_tools import configuration_key
    server = {"id": "guarded", "name": "Guarded", "command": sys.executable, "args": []}
    manager.state["servers"].append(server)
    connection = object()
    manager.connections["guarded"] = connection
    row = {"id": "guarded-stream", "serverId": "guarded", "configuration": configuration_key(server),
           "account": None, "status": "active", "revision": 1, "events": [], "name": "changed",
           "arguments": {}, "mode": "push", "notifications": {}, "gap": False, "cursor": "safe"}
    async def close():
        server["accountBinding"] = {"issuer": "fixture", "subject": "another"}
    stream = SimpleNamespace(close=AsyncMock(side_effect=close))
    manager.state["subscriptions"].append(row)
    manager.events.streams[row["id"]] = (stream, row, connection)
    monkeypatch.setattr(manager, "_connection", AsyncMock(return_value=connection))
    try:
        with pytest.raises(AppError, match="connection or account changed"):
            await manager.events.reconnect({"subscriptionId": row["id"], "expectedRevision": 1}, "not-started")
        stream.close.assert_awaited_once()
        assert row["status"] == "closed"
        assert not any(r["id"] == "not-started" for r in manager.state["subscriptions"])
    finally:
        manager.events.streams.clear()
        manager.connections.pop("guarded", None)


async def test_closed_observation_reconnect_consumes_one_control_intent(manager, monkeypatch):
    from unittest.mock import AsyncMock
    from amplifier_web.errors import AppError
    from amplifier_web.smart_tools import configuration_key
    server = {"id": "guarded", "name": "Guarded", "command": sys.executable, "args": []}
    manager.state["servers"].append(server)
    connection = object()
    manager.connections["guarded"] = connection
    row = {"id": "closed-stream", "serverId": "guarded", "configuration": configuration_key(server),
           "account": None, "status": "closed", "revision": 7, "events": [], "name": "changed",
           "arguments": {}, "mode": "push", "notifications": {}, "gap": False}
    manager.state["subscriptions"].append(row)
    monkeypatch.setattr(manager, "_connection", AsyncMock(return_value=connection))
    started = []
    async def start(args, identity, **kwargs):
        started.append(identity)
        await asyncio.sleep(0)
        return {"subscriptionId": identity, "status": "active"}
    monkeypatch.setattr(manager.events, "start", start)
    try:
        intent = {"subscriptionId": row["id"], "expectedRevision": 7}
        results = await asyncio.gather(
            manager.events.reconnect(intent, "successor-one"),
            manager.events.reconnect(intent, "successor-two"), return_exceptions=True)
        assert len(started) == 1
        assert sum(isinstance(result, AppError) for result in results) == 1
        assert row["revision"] == 8
    finally:
        manager.connections.pop("guarded", None)


@pytest.mark.parametrize("failure", [
    "revision", "account", "during_close", "after_close", "disconnected_initial", "disconnected_after_close",
])
async def test_event_command_marks_only_pre_effect_refusals_not_sent(manager, monkeypatch, failure):
    from unittest.mock import AsyncMock
    from amplifier_web.smart_tools import configuration_key
    from amplifier_web.smart_tool_lifecycle import ConnectionUnavailable
    server = {"id": "guarded", "name": "Guarded", "command": sys.executable, "args": []}
    manager.state["servers"].append(server)
    connection = object()
    manager.connections["guarded"] = connection
    row = {"id": "guarded-stream", "serverId": "guarded", "configuration": configuration_key(server),
           "account": None, "status": "active", "revision": 1, "events": [], "name": "changed",
           "arguments": {}, "mode": "push", "notifications": {}, "gap": False}
    async def close():
        if failure == "during_close":
            raise RuntimeError("close outcome uncertain")
        if failure == "after_close":
            server["accountBinding"] = {"issuer": "fixture", "subject": "another"}
    stream = SimpleNamespace(close=AsyncMock(side_effect=close))
    manager.state["subscriptions"].append(row)
    manager.events.streams[row["id"]] = (stream, row, connection)
    monkeypatch.setattr(manager, "_connection", AsyncMock(return_value=connection))
    if failure == "disconnected_initial":
        monkeypatch.setattr(manager, "_connection", AsyncMock(side_effect=ConnectionUnavailable("disconnected")))
    elif failure == "disconnected_after_close":
        monkeypatch.setattr(manager, "_connection",
                            AsyncMock(side_effect=[connection, ConnectionUnavailable("disconnected")]))
    if failure == "account":
        server["accountBinding"] = {"issuer": "fixture", "subject": "another"}
    args = {"subscriptionId": row["id"], "expectedRevision": 0 if failure == "revision" else 1}
    action = ("smartTools.eventsReconnect" if failure in
              {"after_close", "disconnected_initial", "disconnected_after_close"} else "smartTools.eventsCancel")
    try:
        await manager.command(action, args, "control-command")
        operation = manager.operation("control-command")
        assert operation["target"] == args and operation["action"] == action
        assert operation["status"] == "failed"
        if failure in {"revision", "account", "disconnected_initial"}:
            assert operation["requestState"] == "not_sent"
            assert operation["failureReason"] == "observation_changed"
            stream.close.assert_not_awaited()
            assert row["status"] == "active"
        else:
            assert "requestState" not in operation
            stream.close.assert_awaited_once()
            assert row["status"] == ("closing" if failure == "during_close" else "closed")
    finally:
        manager.events.streams.clear()
        manager.connections.pop("guarded", None)


@pytest.mark.parametrize("change", ["terminal", "connection"])
@pytest.mark.parametrize("action", ["cancel", "reconnect"])
async def test_control_rechecks_after_waiting_for_publication_lock(manager, monkeypatch, change, action):
    from unittest.mock import AsyncMock
    from amplifier_web.mcp_events import EventControlRejected
    from amplifier_web.smart_tools import configuration_key
    server = {"id": "guarded", "name": "Guarded", "command": sys.executable, "args": []}
    manager.state["servers"].append(server)
    connection = object()
    manager.connections["guarded"] = connection
    row = {"id": "guarded-stream", "serverId": "guarded", "configuration": configuration_key(server),
           "account": None, "status": "active", "revision": 1, "events": [], "name": "changed",
           "arguments": {}, "mode": "push", "notifications": {}, "gap": False}
    stream = SimpleNamespace(close=AsyncMock())
    manager.state["subscriptions"].append(row)
    manager.events.streams[row["id"]] = (stream, row, connection)
    monkeypatch.setattr(manager, "_connection", AsyncMock(return_value=connection))
    entered = asyncio.Queue()
    original_change = manager._change
    async def queued(callback, **kwargs):
        entered.put_nowait(True)
        return await original_change(callback, **kwargs)
    monkeypatch.setattr(manager, "_change", queued)
    pending = []
    try:
        async with manager.service.lock:
            if change == "terminal":
                pending.append(asyncio.create_task(manager.events.update(row, status="ended")))
                await asyncio.wait_for(entered.get(), 1)
            intent = {"subscriptionId": row["id"], "expectedRevision": 1}
            operation = (manager.events.cancel(intent) if action == "cancel"
                         else manager.events.reconnect(intent, "not-started"))
            task = asyncio.create_task(operation)
            pending.append(task)
            await asyncio.wait_for(entered.get(), 1)
            if change == "connection":
                manager.connections.pop("guarded")
        results = await asyncio.gather(*pending, return_exceptions=True)
        assert isinstance(results[-1], EventControlRejected)
        stream.close.assert_not_awaited()
        assert row["status"] == ("ended" if change == "terminal" else "active")
        assert row["revision"] == (2 if change == "terminal" else 1)
        assert not any(r["id"] == "not-started" for r in manager.state["subscriptions"])
    finally:
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        manager.events.streams.clear()
        manager.connections.pop("guarded", None)


def test_restarted_observation_advances_saved_control_revision():
    from amplifier_web.mcp_events import Events
    row = {"status": "active", "revision": 65}
    manager = SimpleNamespace(state={"subscriptions": [row]})
    Events(manager)
    assert row["revision"] == 66 and row["status"] == "interrupted"
    Events(manager)
    assert row["revision"] == 66


async def test_extended_wire_push_variants_bounded_and_independent(extended_connected):
    from fixtures.mcp_followup_server import BURST_COMPLETE, BURST_LAST
    manager, _ = extended_connected
    await manager.events.discover({"id": "peer"})
    for name in ("push-sequence", "push-burst", "push-error", "push-terminated", "push-gap"):
        await manager.events.start({"id": "peer", "sessionId": "chat", "name": name,
                                    "arguments": {}, "mode": "push"}, name)
    rows = {row["name"]: row for row in manager.state["subscriptions"]}
    def outcomes():
        return {"burst": len(rows["push-burst"]["events"]) == 100,
                "sequence": len(rows["push-sequence"]["events"]) == 2,
                "gap": rows["push-gap"]["gap"],
                "terminated": rows["push-terminated"]["status"] == "ended",
                "error": bool(rows["push-error"].get("error"))}
    def diagnostic():
        return {"outcomes": outcomes(), "subscriptions": {name: {
            "status": row["status"], "eventCount": len(row["events"]), "gap": row["gap"],
            "cursor": row.get("cursor"), "lastEvent": row["events"][-1].get("eventId") if row["events"] else None,
            "lastNotification": row.get("lastNotification"), "error": row.get("error"),
            "routeError": str(getattr(manager.events.streams.get(row["id"], (None,))[0], "error", None)),
        } for name, row in rows.items()}}
    # Retention is a finite 106-event assertion, not a 100-events-in-8s
    # throughput requirement. Keep the eight-second stall watchdog for each
    # fixed delivery checkpoint (six, at most 20 new frames apart), then require
    # the producer's final heartbeat through the same ordered SDK stream.
    # No progress, missing tail or missing completion still fails boundedly.
    burst = rows["push-burst"]
    for checkpoint in (20, 40, 60, 80, 100, BURST_LAST):
        await observed(lambda: any(event["eventId"] == f"event-{checkpoint}"
                                   for event in burst["events"]), diagnostic=diagnostic)
    await observed(lambda: burst.get("cursor") == BURST_COMPLETE, diagnostic=diagnostic)
    assert all(outcomes().values()), diagnostic()
    assert len({event["eventId"] for event in rows["push-burst"]["events"]}) == 100
    assert [event["eventId"] for event in burst["events"]] == [
        f"event-{number}" for number in range(BURST_LAST - 99, BURST_LAST + 1)]
    assert [event["eventId"] for event in rows["push-sequence"]["events"]] == ["event-one", "event-two"]
    first, second = rows["push-sequence"], rows["push-gap"]
    await manager.events.cancel({"subscriptionId": first["id"], "expectedRevision": first["revision"]})
    assert first["status"] == "closed" and second["status"] == "active"
    await manager.events.reconnect({
        "subscriptionId": second["id"], "expectedRevision": second["revision"]}, "reconnected")
    assert second["status"] == "closed"
    current = next(row for row in manager.state["subscriptions"] if row["id"] == "reconnected")
    assert current["status"] == "active" and current["gap"] is True
    assert not manager.state["operations"]  # Observation never executed event text.