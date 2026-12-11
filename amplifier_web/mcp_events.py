"""Bounded observation views over shared MCP Events and core subscriptions."""
from __future__ import annotations

import asyncio
import copy
import time

from .errors import AppError
from .mcp_interactions import wire
from .smart_tools import configuration_key
from .mcp_view_recovery import account


class EventControlRejected(AppError):
    """A concrete control guard refused before changing or closing a stream."""

    def __init__(self, message):
        super().__init__(message, 409, code="observation_changed")


class Events:
    def __init__(self, manager):
        self.manager = manager
        self.streams = {}
        self.watchers = set()
        self.locks = {}
        state = manager.state
        state.setdefault("eventCatalogs", {})
        state.setdefault("subscriptions", [])
        for row in state["subscriptions"]:
            if row.get("status") in {"starting", "active"}:
                row.update(status="interrupted", revision=row.get("revision", 0) + 1,
                           error="The app restarted. Reconnect explicitly; missed events were not recovered.")

    def guard(self, row, connection):
        server = self.manager._server(row["serverId"])
        if (self.manager.closed or self.manager.connections.get(row["serverId"]) is not connection
                or configuration_key(server) != row["configuration"]
                or account(server) != row["account"]):
            raise AppError("This observation's connection or account changed.", 409)

    async def update(self, row, *, consume=False, check=None, **values):
        def publish(_):
            if check is not None:
                check()
            # This revision fences control intent for this exact observation,
            # not incoming data. Heartbeats/cursors/events still publish through
            # the manager's ordinary state revision; they cannot stale Cancel
            # between rendering the button and dispatching its action.
            changed = consume or "status" in values and values["status"] != row["status"]
            row.update(values, revision=row.get("revision", 0) + int(changed), updatedAt=time.time())
        await self.manager._change(publish)

    async def discover(self, args):
        connection = await self.manager._connection(args["id"])
        server = self.manager._server(args["id"])
        binding = {"serverId": args["id"], "configuration": configuration_key(server), "account": account(server)}
        result = await connection.events_list(cursor=args.get("cursor"),
                                             dispatch_guard=lambda: self.guard(binding, connection))
        self.guard(binding, connection)
        await self.manager._change(lambda state: state["eventCatalogs"].update({
            args["id"]: self.manager._redact(result)}))
        return result

    async def start(self, args, identity, *, expected=None):
        async with self.locks.setdefault(identity, asyncio.Lock()):
            return await self._start(args, identity, expected=expected)

    async def _start(self, args, identity, *, expected=None):
        connection = await self.manager._connection(args["id"])
        if expected is not None:
            previous, original_connection = expected
            self.guard(previous, original_connection)
            if connection is not original_connection:
                raise AppError("This observation's connection or account changed.", 409)
        server = self.manager._server(args["id"])
        row = {"id": identity, "commandId": identity, "serverId": args["id"], "sessionId": args.get("sessionId"),
               "configuration": configuration_key(server), "account": account(server),
               "name": args.get("name"), "mode": args.get("mode", "push"),
               "arguments": copy.deepcopy(args.get("arguments", {})),
               "notifications": copy.deepcopy(args.get("notifications", {})),
               "status": "starting", "revision": 0, "events": [], "gap": args.get("_gap", False)}
        if row["mode"] not in {"poll", "push", "listen"}:
            raise ValueError("Use poll or push. Webhook reception is not supported.")
        def add(state):
            active = [r for r in state["subscriptions"] if r["status"] in {"starting", "active", "closing"}]
            if len(active) >= 32:
                raise ValueError("Close an existing observation before opening another.")
            if any(r["id"] == identity for r in state["subscriptions"]):
                raise AppError("This observation already has a recorded result.", 409)
            finished = [r for r in state["subscriptions"] if r["status"] not in {"starting", "active", "closing"}]
            state["subscriptions"] = active + finished[-50:] + [row]
        await self.manager._change(add)
        guard = lambda: self.guard(row, connection)

        async def receive(event):
            guard()
            if row["status"] not in {"starting", "active"}:
                return
            if isinstance(event, dict):
                values = {key: event[key] for key in ("hasMore", "nextPollMs", "truncated") if key in event}
                values["gap"] = row["gap"] or event.get("truncated") is True
                values["events"] = [*row["events"], *self.manager._redact(event.get("events", []))][-100:]
                if event.get("cursor") is not None:
                    values["cursor"] = event["cursor"]
                else:
                    row.pop("cursor", None)
                await self.update(row, **values)
                return
            if event.context != identity:
                return
            data = self.manager._redact(wire(event.params))
            if event.method in {"notifications/events/active", "notifications/events/event",
                                "notifications/events/heartbeat"} or "cursor" in data:
                if data.get("cursor") is None:
                    row.pop("cursor", None)
                else:
                    row["cursor"] = data["cursor"]
            values = {"gap": row["gap"] or data.get("truncated") is True,
                      "lastNotification": event.method}
            if event.method == "notifications/events/event":
                values["events"] = [*row["events"], data][-100:]
            elif event.method == "notifications/events/terminated":
                values["status"] = "ended"
            elif event.method == "notifications/events/error":
                values["error"] = "The server reported an event delivery error."
            elif event.method == "notifications/events/heartbeat":
                values["heartbeatAt"] = time.time()
            elif event.method.endswith("/list_changed") or event.method.endswith("/updated"):
                values["events"] = [*row["events"], {"method": event.method, "params": data}][-100:]
            await self.update(row, **values)

        try:
            if row["mode"] == "poll":
                stream = await connection.events_watch_poll(row["name"], row["arguments"], receive,
                                                            context=identity, dispatch_guard=guard)
            elif row["mode"] == "push":
                stream = await connection.events_stream(row["name"], row["arguments"], receive,
                    context=identity, cursor=args.get("cursor"), dispatch_guard=guard)
            else:
                from amplifier_module_tool_mcp.subscriptions import SubscriptionOptions
                options = args.get("notifications", {})
                stream = await connection.subscribe(SubscriptionOptions(
                    tools_list_changed=options.get("toolsListChanged", False),
                    resources_list_changed=options.get("resourcesListChanged", False),
                    prompts_list_changed=options.get("promptsListChanged", False),
                    events_list_changed=options.get("eventsListChanged", False),
                    resource_subscriptions=tuple(options.get("resourceSubscriptions", []))),
                    receive, context=identity, dispatch_guard=guard)
            self.streams[identity] = (stream, row, connection)
            await self.update(row, status="active", honored=getattr(stream, "honored", None))

            async def watch():
                try:
                    await stream.wait()
                    if row["status"] == "active":
                        await self.update(row, status="ended")
                except asyncio.CancelledError:
                    if row["status"] == "active":
                        await self.update(row, status="interrupted", gap=True,
                                          error="Observation stopped. Reconnect explicitly; missed history is not assumed recovered.")
                    raise
                except Exception:
                    await self.update(row, status="interrupted", gap=True,
                                      error="Observation ended. Reconnect explicitly; missed history is not assumed recovered.")
                finally:
                    self.streams.pop(identity, None)
            watcher = asyncio.create_task(watch())
            self.watchers.add(watcher)
            watcher.add_done_callback(self.watchers.discard)
            return {"subscriptionId": identity, "status": row["status"]}
        except BaseException:
            await self.update(row, status="failed", error="The observation could not start.")
            raise

    async def cancel(self, args):
        async with self.locks.setdefault(args["subscriptionId"], asyncio.Lock()):
            return await self._cancel(args)

    def check_control(self, row, args, connection=None):
        if args.get("expectedRevision") != row["revision"]:
            raise EventControlRejected("This observation changed. Read its current revision.")
        if row["status"] == "starting":
            raise EventControlRejected("This observation is still starting. Inspect its result before closing.")
        if connection is not None:
            try:
                self.guard(row, connection)
            except AppError as exc:
                raise EventControlRejected(str(exc)) from exc

    async def _cancel(self, args, *, reconnect_connection=None):
        held = self.streams.get(args["subscriptionId"])
        if held is None:
            row = next((r for r in self.manager.state["subscriptions"] if r["id"] == args["subscriptionId"]), None)
            if row is not None:
                await self.update(row, status="closed", consume=reconnect_connection is not None,
                                  check=lambda: self.check_control(row, args, reconnect_connection))
            return {"subscriptionId": args["subscriptionId"], "status": "closed"}
        stream, row, connection = held
        # Receive/watch updates use the same publication lock. Validate there,
        # before the first state change, so a queued lifecycle/disconnect cannot
        # overtake the check or strand a rejected command in "closing".
        await self.update(row, status="closing",
                          check=lambda: self.check_control(row, args, connection))
        await stream.close()
        self.streams.pop(row["id"], None)
        await self.update(row, status="closed")
        return {"subscriptionId": row["id"], "status": "closed"}

    async def reconnect(self, args, identity):
        async with self.locks.setdefault(args["subscriptionId"], asyncio.Lock()):
            return await self._reconnect(args, identity)

    async def _reconnect(self, args, identity):
        previous = next((row for row in self.manager.state["subscriptions"]
                         if row["id"] == args["subscriptionId"]), None)
        if previous is None or previous["revision"] != args["expectedRevision"]:
            raise EventControlRejected("This observation changed. Read its current revision.")
        from .smart_tool_lifecycle import ConnectionUnavailable
        try:
            connection = await self.manager._connection(previous["serverId"])
        except ConnectionUnavailable as exc:
            # Only this first lookup precedes all effects. The lookup in _start
            # follows closing/consumption and must retain its uncertain outcome.
            raise EventControlRejected(str(exc)) from exc
        try:
            self.guard(previous, connection)
        except AppError as exc:
            raise EventControlRejected(str(exc)) from exc
        # Snapshot the safe watermark before closing; no null cursor is saved.
        request = {"id": previous["serverId"], "sessionId": previous.get("sessionId"),
                   "name": previous["name"], "arguments": previous["arguments"], "mode": previous["mode"],
                   "notifications": previous["notifications"], "_gap": previous["gap"]}
        if previous["mode"] == "push" and previous.get("cursor") is not None:
            request["cursor"] = previous["cursor"]
        # Even reconnecting an already-closed row consumes that control intent.
        # A concurrent command with the same revision cannot open a second stream.
        await self._cancel(args, reconnect_connection=connection)
        # Closing can await. A replacement connection/account must not turn an
        # intent for the original stream into a new observation elsewhere.
        return await self.start(request, identity, expected=(previous, connection))

    async def close(self):
        for stream, _, _ in list(self.streams.values()):
            await stream.close()
        self.streams.clear()
        if self.watchers:
            await asyncio.gather(*self.watchers, return_exceptions=True)