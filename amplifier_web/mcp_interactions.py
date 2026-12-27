"""Per-call human input over module-owned MCP continuations.

Only bounded status metadata belongs in smart_tool_operations. URLs, schemas,
answers and opaque SDK continuation state never enter shared state or commands.
Restart interrupts this in-memory interaction; it does not recreate a mutation.
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlsplit
import uuid

from .errors import AppError


def wire(value):
    return value.model_dump(mode="json", by_alias=True, exclude_none=True) if hasattr(value, "model_dump") else copy.deepcopy(value)


def external_url(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 8192 or any(ord(c) < 33 or ord(c) == 127 for c in value):
        raise ValueError("The server supplied an invalid external URL.")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("The server supplied an invalid external URL.")
    # Preserve the literal full URL: no fetching, canonicalization or previews.
    return value


@dataclass
class Invocation:
    operation: dict
    connection: object
    configuration: str
    account: object
    client: str | None
    source: str
    pending: object = None
    inputs: dict = field(default_factory=dict)
    responses: dict = field(default_factory=dict)
    submissions: dict = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    revision: int = 0
    dispatch_guard: object = None


@dataclass
class Continuing:
    """Internal return marker, never serialized into a model tool result."""
    operation_id: str


class Interactions:
    def __init__(self, manager):
        self.manager = manager
        self.active = {}
        self.salt = secrets.token_bytes(32)

    def bind(self, operation, connection, server, client=None):
        from .smart_tools import configuration_key
        from .mcp_view_recovery import account
        scope = Invocation(operation, connection, configuration_key(server), account(server), client,
                           connection.source_binding)
        self.active[operation["id"]] = scope
        return scope

    def guard(self, scope):
        from .smart_tools import configuration_key
        from .mcp_view_recovery import account
        identity = scope.operation["target"]["id"]
        row = self.manager._server(identity)
        if (self.active.get(scope.operation["id"]) is not scope or self.manager.closed
                or self.manager.connections.get(identity) is not scope.connection
                or configuration_key(row) != scope.configuration or account(row) != scope.account):
            raise AppError("This connection or account changed. Previous work was not replayed.", 409)
        if (getattr(scope.connection, "failure", None)
                or getattr(scope.connection, "task", None) and scope.connection.task.done()
                or row.get("accountBinding") and row.get("account", {}).get("status") != "verified"):
            raise AppError("This connection or account is no longer available.", 409)
        try:
            source = scope.connection.source_binding
        except Exception:
            raise AppError("This connection's authorization is no longer available.", 409) from None
        if source != scope.source:
            raise AppError("This connection's authorization changed. Previous work was not replayed.", 409)
        if scope.dispatch_guard is not None:
            scope.dispatch_guard()
        if scope.pending is not None and scope.pending.expires_at is not None and scope.pending.expires_at <= time.time():
            raise AppError("This input request expired. Previous work was not replayed.", 409)

    async def publish(self, scope, **values):
        def update(state):
            scope.revision += 1
            scope.operation.update(values, revision=scope.revision, updatedAt=time.time())
            self.manager.persist_operation(scope.operation)
            for index, row in enumerate(state["operations"]):
                if row["id"] == scope.operation["id"]:
                    state["operations"][index] = scope.operation
                    break
        await self.manager._change(update)

    async def invoke(self, operation_id, connection, name, arguments, *, timeout, dispatch_guard=None, task=False, method="call_tool"):
        from amplifier_module_tool_mcp.interaction import DispatchStatus, InteractionHandlers
        operation = self.manager.operation(operation_id)
        if operation is None:
            raise AppError("This tool operation is unavailable.", 409)
        server = self.manager._server(operation["target"]["id"])
        clients = getattr(self.manager.service, "clients", None)
        scope = self.bind(operation, connection, server, clients.current.get() if clients else None)
        scope.dispatch_guard = dispatch_guard

        def guard():
            self.guard(scope)

        async def defer(*_):
            return None

        async def progress(event):
            if event.context != operation_id or self.active.get(operation_id) is not scope:
                return
            self.guard(scope)
            old = scope.operation.get("progress", {})
            if event.progress < old.get("progress", 0):
                return
            await self.publish(scope, progress={"progress": event.progress,
                **({"total": event.total} if event.total is not None else {}),
                **({"message": self.manager._redact(event.message)[:1000]} if event.message else {})})

        dispatch_status = DispatchStatus()
        try:
            positional = (name, arguments) if method == "call_tool" else (name,)
            result = await connection.invoke(method, *positional, context=operation_id,
                handlers=InteractionHandlers(form=defer, url=defer), progress=progress,
                task=task, timeout=timeout, dispatch_guard=guard, dispatch_status=dispatch_status)
            return await self.accept(scope, result)
        except BaseException as exc:
            self.active.pop(operation_id, None)
            if isinstance(exc, asyncio.CancelledError):
                raise
            if not dispatch_status.started:
                from amplifier_module_tool_mcp.schema import SchemaValidationError
                if isinstance(exc, TimeoutError):
                    message = "The MCP request timed out before dispatch; it was not sent."
                elif isinstance(exc, SchemaValidationError):
                    message = "Arguments failed local schema validation; inspect the current tool schema."
                else:
                    message = "The MCP request was refused before dispatch; check the current connection, permissions and request."
                await self.publish(scope, requestState="not_sent")
                raise AppError(message, 409, code="mcp_request_not_sent",
                               receipt={"operationId": operation_id, "requestState": "not_sent"}) from None
            if isinstance(exc, TimeoutError):
                # An active request timed out after dispatch; close the transport
                # rather than reusing uncertain connection state, without letting
                # a transport close error mask the sanitized timeout failure.
                try:
                    await connection.close()
                except Exception:
                    pass
                # Preserve a known failure category without exposing a server's
                # exception text (which may contain private input or a URL).
                raise AppError("The MCP request timed out. Its outcome is unconfirmed; work was not replayed.", 409) from None
            raise AppError("The MCP request could not finish. Its outcome is unconfirmed; work was not replayed.", 409) from None

    async def accept(self, scope, result, *, publish=True, lock_owned=False):
        self.guard(scope)
        if result.context != scope.operation["id"]:
            raise AppError("The tool returned another operation's continuation.", 409)
        if result.kind == "complete":
            self.active.pop(scope.operation["id"], None)
            scope.inputs.clear()
            scope.responses.clear()
            scope.submissions.clear()
            return result.result
        if result.kind == "task":
            # Server-owned status may be read after catalog refresh; the module
            # retains the original task contract. No original tool is recalled.
            scope.dispatch_guard = None
            return await self.manager.tasks.accept(scope, result.task, lock_owned=lock_owned)
        if result.kind != "input_required" or result.pending is None:
            raise ValueError("The tool returned an unsupported interaction result.")
        pending = result.pending
        if pending.context != scope.operation["id"] or not pending.supported:
            raise ValueError("This tool requested unsupported input.")
        inputs = {}
        server = self.manager._server(scope.operation["target"]["id"])
        server_origin = server.get("url") or "stdio:" + server["id"]
        for identity, value in pending.input_requests.items():
            request = wire(value)
            params = request.get("params", {})
            mode = params.get("mode", "form")
            if request.get("method") != "elicitation/create" or mode not in {"form", "url"}:
                raise ValueError("This tool requested unsupported input.")
            if len(json.dumps(params, ensure_ascii=False).encode()) > 64_000:
                raise ValueError("This input request is too large.")
            if mode == "url":
                external_url(params.get("url"))
            local = uuid.uuid4().hex
            inputs[local] = {"wireId": identity, "params": params,
                "public": {"id": local, "revision": 1, "mode": mode, "status": "pending",
                           "serverOrigin": server_origin, "requestOrigin": scope.operation.get("origin"),
                           **({"expiresAt": pending.expires_at} if pending.expires_at is not None else {})}}
        if len(inputs) > 32:
            raise ValueError("This tool requested an unsupported number of inputs.")
        scope.pending, scope.inputs, scope.responses, scope.submissions = pending, inputs, {}, {}
        if publish:
            await self._publish_inputs(scope)
        return Continuing(scope.operation["id"])

    async def _publish_inputs(self, scope):
        inputs = [copy.deepcopy(row["public"]) for row in scope.inputs.values()]
        ready = bool(scope.responses) if scope.operation.get("task") else len(scope.responses) == len(inputs)
        current = next((row for row in inputs if row["status"] == "pending"), inputs[0] if inputs else None)
        await self.publish(scope, status="running", pendingInput=current, pendingInputs=inputs,
            continuation={"status": "ready" if ready else "input_required"},
            sessionId=scope.operation["target"].get("sessionId"),
            serverId=scope.operation["target"]["id"])

    def private_scope(self, operation_id, client_id):
        scope = self.active.get(operation_id)
        if scope is None or scope.pending is None:
            raise AppError("This input is no longer available. Read the operation's current status.", 409)
        self.guard(scope)
        clients = self.manager.service.clients
        client = clients.records.get(client_id)
        session_id = scope.operation["target"].get("sessionId")
        if (not client_id or not client or client.get("kind") != "web"
                or scope.client not in (None, client_id)
                or session_id and client.get("selectedSessionId") != session_id):
            raise AppError("Open the originating conversation in its browser to answer.", 403)
        return scope

    def private_read(self, operation_id, client_id, input_id, revision):
        scope = self.private_scope(operation_id, client_id)
        item = scope.inputs.get(input_id)
        if not item:
            raise AppError("This input request was replaced.", 409)
        # A later revision may settle an ambiguous POST; reading never replays it.
        if type(revision) is not int or revision > item["public"]["revision"]:
            raise AppError("This input revision is not available.", 409)
        result = copy.deepcopy(item["public"])
        if result["status"] == "pending":
            result.update(copy.deepcopy(item["params"]))
        return {"input": result, "operationRevision": scope.revision}

    async def respond(self, operation_id, client_id, payload):
        from amplifier_module_tool_mcp.interaction import validate_input
        if not isinstance(payload, dict) or set(payload) - {"requestId", "inputId", "revision", "action", "content"}:
            raise AppError("Invalid input response.", 400)
        request_id = payload.get("requestId")
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 100:
            raise AppError("A stable input response ID is required.", 400)
        encoded = json.dumps(payload, sort_keys=True, allow_nan=False).encode()
        if len(encoded) > 64_000:
            raise AppError("This response is too large.", 400)
        fingerprint = hmac.new(self.salt, encoded, hashlib.sha256).hexdigest()
        scope = self.private_scope(operation_id, client_id)
        async with scope.lock:
            self.private_scope(operation_id, client_id)
            prior = scope.submissions.get(request_id)
            if prior:
                if prior[0] != fingerprint:
                    raise AppError("This response ID was already used.", 409)
                reply = copy.deepcopy(prior[1])
                current = scope.inputs.get(payload.get("inputId"))
                if current is None:
                    # Retain the settled response identity without reopening an
                    # external step removed/replaced by a later task snapshot.
                    reply.pop("url", None)
                    reply["input"]["status"] = "expired"
                elif current["public"]["revision"] > reply["input"]["revision"]:
                    reply.pop("url", None)
                    reply["input"] = copy.deepcopy(current["public"])
                return reply
            item = scope.inputs.get(payload.get("inputId"))
            if (not item or item["public"]["status"] != "pending"
                    or type(payload.get("revision")) is not int
                    or item["public"]["revision"] != payload["revision"]):
                raise AppError("This input changed or was already answered.", 409)
            action, mode = payload.get("action"), item["public"]["mode"]
            if action not in {"accept", "decline", "cancel", "open"} or mode == "url" and action == "accept" or mode == "form" and action == "open":
                raise AppError("Choose an offered input response.", 400)
            response = {"action": "accept" if action == "open" else action}
            if mode == "form" and action == "accept":
                try:
                    await validate_input(item["params"]["requestedSchema"], payload.get("content"))
                except Exception:
                    raise AppError("Check the form fields and try again.", 400) from None
                response["content"] = copy.deepcopy(payload.get("content"))
            elif "content" in payload:
                raise AppError("This response does not accept form content.", 400)
            self.private_scope(operation_id, client_id)
            if scope.inputs.get(payload.get("inputId")) is not item:
                raise AppError("This input changed during validation.", 409)
            scope.client = client_id
            item["public"].update(status={"accept": "accepted", "open": "opened", "decline": "declined", "cancel": "cancelled"}[action],
                                  revision=item["public"]["revision"] + 1)
            scope.responses[item["wireId"]] = response
            await self._publish_inputs(scope)
            reply = {"accepted": True, "input": copy.deepcopy(item["public"]), "operationRevision": scope.revision}
            if action == "open":
                reply["url"] = external_url(item["params"]["url"])
            scope.submissions[request_id] = (fingerprint, copy.deepcopy(reply))
            return reply

    async def resume(self, args):
        identity = args["operationId"]
        scope = self.active.get(identity)
        if scope is None:
            raise AppError("This continuation is unavailable. Work was not replayed.", 409)
        async with scope.lock:
            self.guard(scope)
            if scope.operation.get("task"):
                raise AppError("Use taskUpdate for server-owned task input, not an MCP continuation.", 409)
            if (scope.pending is None or type(args.get("expectedRevision")) is not int
                    or args["expectedRevision"] != scope.revision or len(scope.responses) != len(scope.inputs)):
                raise AppError("Read the current operation and answer its inputs before continuing.", 409)
            pending = scope.pending
            responses = copy.deepcopy(scope.responses)
            # Consume the local decision before awaiting the single new SDK RPC.
            scope.pending, scope.inputs, scope.responses = None, {}, {}
            await self.publish(scope, pendingInput=None, pendingInputs=[],
                               continuation={"status": "running"})
            try:
                result = await scope.connection.resume(pending.continuation_id, responses,
                    context=identity, dispatch_guard=lambda: self.guard(scope))
                value = await self.accept(scope, result, lock_owned=True)
                if not isinstance(value, Continuing):
                    error = isinstance(value, dict) and value.get("isError") is True
                    failure_reason = {"failureReason": "tool_error"} if error and scope.operation.get("action") == "smartTools.call" else {}
                    await self.publish(scope, status="failed" if error else "completed",
                        result=self.manager._redact(value), continuation=None,
                        error="The tool reported an error." if error else None, **failure_reason)
            except BaseException as exc:
                self.active.pop(identity, None)
                await self.publish(scope, status="interrupted", continuation={"status": "interrupted"},
                                   error="The continuation could not finish. Work was not replayed.")
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise AppError("The continuation could not finish. Its outcome is unconfirmed; work was not replayed.", 409) from None
        return {"operationId": identity, "status": scope.operation["status"], "revision": scope.revision}

    async def disconnected(self, connection):
        for identity, scope in list(self.active.items()):
            if scope.connection is not connection:
                continue
            self.active.pop(identity, None)
            scope.pending = None
            scope.inputs.clear()
            scope.responses.clear()
            scope.submissions.clear()
            if scope.operation.get("task", {}).get("status") in {"completed", "failed", "cancelled"}:
                continue
            await self.publish(scope, status="interrupted", pendingInput=None, pendingInputs=[],
                continuation={"status": "interrupted"},
                error="The connection closed. Previous work was not replayed.")


def routes(app, manager):
    """Only the signed-in browser may read or answer private MCP input."""
    from aiohttp import web
    from .prompt_suggestions import BROWSER

    def browser():
        current = BROWSER.get()
        if not current or not current["valid"]():
            raise AppError("Answer this input in the signed-in browser.", 403)
        return manager.service.clients.current.get()

    async def read(request):
        try:
            revision = int(request.query["revision"])
        except (KeyError, ValueError):
            raise AppError("Choose an input revision.", 400) from None
        value = manager.interactions.private_read(request.match_info["identity"], browser(),
            request.query.get("inputId"), revision)
        return web.json_response(value, headers={"Cache-Control": "no-store"})

    async def respond(request):
        client_id = browser()
        if request.content_length is not None and request.content_length > 64_000:
            raise AppError("This response is too large.", 400)
        # Do not return JSON parser diagnostics containing fragments of answers.
        try:
            data = bytearray()
            async for chunk in request.content.iter_chunked(8192):
                data.extend(chunk)
                if len(data) > 64_000:
                    raise AppError("This response is too large.", 400)
            payload = json.loads(data)
        except (ValueError, UnicodeError):
            raise AppError("Invalid input response.", 400) from None
        value = await manager.interactions.respond(request.match_info["identity"], client_id, payload)
        return web.json_response(value, headers={"Cache-Control": "no-store"})

    app.router.add_get("/api/smart-tools/operations/{identity}/input", read)
    app.router.add_post("/api/smart-tools/operations/{identity}/input", respond)