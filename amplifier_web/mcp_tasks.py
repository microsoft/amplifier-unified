"""Tasks are server-owned work, projected through existing Smart Tool operations."""
from __future__ import annotations

import asyncio
import copy
import json
from types import SimpleNamespace

from .errors import AppError
from .mcp_interactions import Continuing, wire

TERMINAL = {"completed", "failed", "cancelled"}


class Tasks:
    def __init__(self, manager):
        self.manager = manager
        self.handles = {}
        self.locks = {}
        self.subscriptions = {}
        self.watchers = set()
        manager.service.db.execute(
            "CREATE TABLE IF NOT EXISTS smart_tool_task_bindings (id TEXT PRIMARY KEY, value TEXT NOT NULL)")

    def save(self, scope, handle, *, cancel=False, submitted=()):
        identity = scope.operation["id"]
        task = scope.connection.export_task(handle.handle_id, context=identity)
        prior = self.manager.service.db.execute(
            "SELECT value FROM smart_tool_task_bindings WHERE id=?", (identity,)).fetchone()
        previous = json.loads(prior[0])["task"] if prior else {}
        # This same private binding is the durable before-send fence. Never let
        # an older GET overwrite a cancellation or submitted-input decision.
        task["submitted"] = sorted(set(task.get("submitted", [])) |
                                   set(previous.get("submitted", [])) | set(submitted))
        task["cancellationRequested"] = (cancel or task.get("cancellationRequested", False)
                                         or previous.get("cancellationRequested", False))
        value = {"task": task,
                 "configuration": scope.configuration, "account": scope.account,
                 "serverId": scope.operation["target"]["id"], "clientId": scope.client}
        self.manager.service.db.execute("INSERT OR REPLACE INTO smart_tool_task_bindings VALUES (?, ?)",
            (identity, json.dumps(value)))
        self.manager.service.db.commit()
        return task

    async def accept(self, scope, handle, *, lock_owned=False):
        if not lock_owned:
            async with scope.lock:
                return await self.accept(scope, handle, lock_owned=True)
        self.handles[scope.operation["id"]] = handle
        # Capture a durable handle before fetching detail, including a task that
        # was already terminal in its creation response.
        await self._project(scope, handle)
        handle = await scope.connection.task_get(handle.handle_id, context=scope.operation["id"],
            dispatch_guard=lambda: self.manager.interactions.guard(scope))
        await self._project(scope, handle)
        return Continuing(scope.operation["id"])

    async def project(self, scope, handle):
        async with scope.lock:
            await self._project(scope, handle)

    async def _project(self, scope, handle, *, acknowledged_inputs=()):
        identity = scope.operation["id"]
        self.manager.interactions.guard(scope)
        current = self.handles.get(identity)
        if current is not None and current.handle_id == handle.handle_id and current.revision > handle.revision:
            return
        self.handles[identity] = handle
        saved = self.save(scope, handle)
        detail = wire(handle.detail) or {}
        task = {key: detail[key] for key in
                ("taskId", "status", "createdAt", "lastUpdatedAt", "ttlMs", "pollIntervalMs")
                if key in detail}
        task.update(taskId=handle.task_id, status=handle.status,
                    cancelRequested=saved["cancellationRequested"], updateRequested=handle.update_requested,
                    outcomeUnknown=handle.outcome_unknown, pollIntervalMs=handle.poll_interval_ms)
        task["following"] = identity in self.subscriptions
        # Host-local input IDs, never answers or server wire keys. A successful
        # update ACK is retained even if the next GET removes those inputs.
        # A lost server reply cannot acquire this witness merely from a GET.
        task["submittedInputIds"] = sorted(set(scope.operation.get("task", {}).get("submittedInputIds", [])) |
                                          set(acknowledged_inputs))
        if detail.get("statusMessage") is not None:
            task["statusMessage"] = self.manager._redact(str(detail["statusMessage"]))[:1000]
        updates = {"task": task, "sessionId": scope.operation["target"].get("sessionId"),
                   "serverId": scope.operation["target"]["id"], "error": None}
        if handle.status in TERMINAL and detail:
            updates.update(status=handle.status, pendingInput=None, pendingInputs=[], continuation=None)
            if handle.status == "completed":
                # A completed tool's isError is still a COMPLETED task.
                updates["result"] = self.manager._redact(detail["result"])
            if handle.status == "failed":
                updates["error"] = "The server reported that this task failed."
            scope.pending, scope.inputs, scope.responses = None, {}, {}
            await self.manager.interactions.publish(scope, **updates)
            return
        await self.manager.interactions.publish(scope, status="running", **updates)
        requests = detail.get("inputRequests") if handle.status == "input_required" else None
        if requests:
            # Repeated GET may report submitted keys until the server consumes
            # an update. Keep the same local controls and settled answers.
            existing = {row["wireId"]: row for row in scope.inputs.values()}
            if set(requests) == set(existing) and all(
                    wire(value).get("params", {}) == existing[key]["params"]
                    for key, value in requests.items()):
                for item in existing.values():
                    if item["wireId"] in saved["submitted"]:
                        if item["public"]["status"] != "submitted":
                            item["public"].update(status="submitted", revision=item["public"]["revision"] + 1)
                        scope.responses.pop(item["wireId"], None)
                await self.manager.interactions._publish_inputs(scope)
                return
            previous_responses, previous_submissions = scope.responses, scope.submissions
            pending = SimpleNamespace(context=identity, supported=True, input_requests=requests,
                expires_at=handle.expires_at, continuation_id=handle.handle_id)
            await self.manager.interactions.accept(scope, SimpleNamespace(
                context=identity, kind="input_required", pending=pending), publish=False)
            # A task may add or remove outstanding keys after a partial update.
            # Never recreate an already answered same-key control.
            for local, item in list(scope.inputs.items()):
                before = existing.get(item["wireId"])
                if before and before["params"] == item["params"]:
                    scope.inputs.pop(local)
                    scope.inputs[before["public"]["id"]] = before
                    if item["wireId"] in previous_responses:
                        scope.responses[item["wireId"]] = previous_responses[item["wireId"]]
                if item["wireId"] in saved["submitted"]:
                    current = before if before and before["params"] == item["params"] else item
                    if current["public"]["status"] != "submitted":
                        current["public"].update(status="submitted", revision=current["public"]["revision"] + 1)
                    scope.responses.pop(item["wireId"], None)
            scope.submissions = previous_submissions
            await self.manager.interactions._publish_inputs(scope)
        elif scope.pending is not None:
            scope.pending, scope.inputs, scope.responses = None, {}, {}
            await self.manager.interactions.publish(scope, pendingInput=None, pendingInputs=[], continuation=None)

    async def recover(self, identity):
        from .smart_tools import configuration_key
        from .mcp_view_recovery import account
        from amplifier_module_tool_mcp.interaction import InteractionHandlers
        row = self.manager.service.db.execute(
            "SELECT value FROM smart_tool_task_bindings WHERE id=?", (identity,)).fetchone()
        operation = self.manager.operation(identity)
        if row is None or operation is None:
            raise AppError("This saved task is unavailable.", 404)
        saved = json.loads(row[0])
        if operation.get("task", {}).get("cancelRequested"):
            saved["task"]["cancellationRequested"] = True
        server = self.manager._server(saved["serverId"])
        if configuration_key(server) != saved["configuration"] or account(server) != saved["account"]:
            raise AppError("This task belongs to a different connection or account.", 409)
        connection = await self.manager._connection(saved["serverId"])
        stream = self.subscriptions.pop(identity, None)
        if stream:
            await stream.close()

        async def defer(*_):
            return None
        handle = connection.restore_task(saved["task"], context=identity,
                                        handlers=InteractionHandlers(form=defer, url=defer))
        scope = self.manager.interactions.bind(operation, connection, server, saved.get("clientId"))
        scope.revision = operation.get("revision", 0)
        self.handles[identity] = handle
        return scope, handle

    async def execute(self, action, args):
        identity = args["operationId"]
        async with self.locks.setdefault(identity, asyncio.Lock()):
            scope = self.manager.interactions.active.get(identity)
            handle = self.handles.get(identity)
            if action == "taskRecover":
                operation = self.manager.operation(identity)
                if operation is None or operation.get("revision") != args.get("expectedRevision"):
                    raise AppError("This task changed. Read its current revision.", 409)
                scope, handle = await self.recover(identity)
            if scope is None or handle is None:
                raise AppError("Reconnect the same account, then recover this saved task.", 409)
            async with scope.lock:
                return await self._execute_locked(action, args, scope, handle)

    async def _execute_locked(self, action, args, scope, handle):
        identity = args["operationId"]
        # Check AFTER taking the same lock as respond/projection. A later answer
        # cannot silently join an earlier action's intended partial batch.
        self.manager.interactions.guard(scope)
        if action in {"taskCancel", "taskUpdate", "taskRecover"} and args.get("expectedRevision") != scope.revision:
            raise AppError("This task changed. Read its current revision.", 409)
        if action == "taskCancel" and scope.operation.get("task", {}).get("cancelRequested"):
            raise AppError("Cancellation was already requested. Check the task status instead.", 409)
        if action == "taskUpdate" and not scope.responses:
            raise AppError("Answer the pending inputs before continuing this task.", 409)
        if action == "taskUpdate":
            previous = self.manager.service.db.execute(
                "SELECT value FROM smart_tool_task_bindings WHERE id=?", (identity,)).fetchone()
            submitted = set(json.loads(previous[0])["task"].get("submitted", [])) if previous else set()
            if submitted.intersection(scope.responses):
                raise AppError("These task inputs were already submitted. Read task status instead.", 409)
        def guard():
            self.manager.interactions.guard(scope)
        acknowledged_inputs = ()
        try:
            if action == "taskCancel":
                self.save(scope, handle, cancel=True)
                await self.manager.interactions.publish(scope,
                    task={**scope.operation["task"], "cancelRequested": True})
                handle = await scope.connection.task_cancel(handle.handle_id, context=identity, dispatch_guard=guard)
            elif action == "taskUpdate":
                self.save(scope, handle, submitted=scope.responses)
                responses, scope.responses = scope.responses, {}
                handle = await scope.connection.task_update(handle.handle_id, responses,
                    context=identity, dispatch_guard=guard)
                acknowledged_inputs = [row["public"]["id"] for row in scope.inputs.values()
                                       if row["wireId"] in responses]
            else:
                handle = await scope.connection.task_get(handle.handle_id, context=identity, dispatch_guard=guard)
            await self._project(scope, handle, acknowledged_inputs=acknowledged_inputs)
        except BaseException as exc:
            if action in {"taskCancel", "taskUpdate"}:
                current = next((h for h in scope.connection.known_tasks(context=identity)
                                if h.handle_id == handle.handle_id), None)
                if current is not None:
                    self.save(scope, current)
                await self.manager.interactions.publish(scope,
                    task={**scope.operation.get("task", {}), "outcomeUnknown": True},
                    error="The task request could not be confirmed. Check its status; do not repeat it.")
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise AppError("The task request could not be confirmed. Read its status; work was not replayed.", 409) from None
        return {"operationId": identity, "revision": scope.revision, "task": copy.deepcopy(scope.operation["task"]),
                **({"result": copy.deepcopy(scope.operation.get("result"))} if action == "taskResult" else {})}

    async def subscribe(self, args):
        async with self.locks.setdefault(args["operationId"], asyncio.Lock()):
            return await self._subscribe(args)

    async def _subscribe(self, args):
        from amplifier_module_tool_mcp.subscriptions import SubscriptionOptions
        identity = args["operationId"]
        scope = self.manager.interactions.active.get(identity)
        handle = self.handles.get(identity)
        if scope is None or handle is None or args["expectedRevision"] != scope.revision:
            raise AppError("Read or recover this task before following it.", 409)
        if identity in self.subscriptions:
            return {"operationId": identity, "following": True}
        guard = lambda: self.manager.interactions.guard(scope)

        async def changed(event):
            if event.context == identity and event.method == "notifications/tasks":
                async with scope.lock:
                    guard()
                    updated = next(h for h in scope.connection.known_tasks(context=identity)
                                   if h.handle_id == handle.handle_id)
                    await self._project(scope, updated)
        stream = await scope.connection.subscribe(
            SubscriptionOptions(task_handles=(handle.handle_id,)), changed, context=identity, dispatch_guard=guard)
        self.subscriptions[identity] = stream
        async with scope.lock:
            guard()
            await self.manager.interactions.publish(scope,
                task={**scope.operation["task"], "following": True, "honored": stream.honored})
        async def watch():
            interrupted = False
            try:
                await stream.wait()
            except asyncio.CancelledError:
                interrupted = True
                raise
            except Exception:
                interrupted = True
            finally:
                if self.subscriptions.get(identity) is stream:
                    self.subscriptions.pop(identity)
                    async with scope.lock:
                        if self.manager.interactions.active.get(identity) is scope and not self.manager.closed:
                            await self.manager.interactions.publish(scope,
                                task={**scope.operation["task"], "following": False,
                                      "observationInterrupted": interrupted})
        watcher = asyncio.create_task(watch())
        self.watchers.add(watcher)
        watcher.add_done_callback(self.watchers.discard)
        return {"operationId": identity, "following": True, "honored": stream.honored}

    async def close(self):
        for stream in list(self.subscriptions.values()):
            await stream.close()
        self.subscriptions.clear()
        if self.watchers:
            await asyncio.gather(*self.watchers, return_exceptions=True)