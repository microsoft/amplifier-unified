"""Finite MCP wire peer for the host's installed all-feature journeys.

Both transports use the same state machine. This is test input, not an MCP
client/transport implementation. It never contacts an external account.

--extended adds selectable event scenarios and terminal-task tools; the default
catalog and journeys stay unchanged. --app-html reads an already-built, local
canonical SDK fixture verbatim (no bundling, fetching or synthetic SDK here).

Extended Events names work through normal discovery/subscription UI:
poll-gap (bootstrap, gap/hasMore, duplicate/new, idle), push-sequence (duplicate
then later data), push-burst (106 unique items), push-error (nonterminal error
then later data), push-terminated, push-gap (later active/truncated frame).
task-cancelled confirms Cancel only on later GET; task-failed is a JSON-RPC task
failure; task-tool-error completes with isError; task-notify completes via listen.
Extended core listen emits only requested catalog/resource notifications.
Those changes require the explicit notify-catalog tool, never a startup timer:
the module's ordinary background catalog listener must not invalidate unrelated
Events scenarios just because it connected.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
import uuid

TASKS = "io.modelcontextprotocol/tasks"
SKILLS = "io.modelcontextprotocol/skills"
EVENTS = "io.modelcontextprotocol/events"
CAPS = "io.modelcontextprotocol/clientCapabilities"
SUBSCRIPTION = "io.modelcontextprotocol/subscriptionId"
EVENT_SCENARIOS = {
    "poll-gap": ["poll"],
    "push-sequence": ["push"],
    "push-burst": ["push"],
    "push-error": ["push"],
    "push-terminated": ["push"],
    "push-gap": ["push"],
}
TASK_SCENARIOS = ("task-cancelled", "task-failed", "task-tool-error", "task-notify")
BURST_LAST = 106
BURST_COMPLETE = f"burst-complete-{BURST_LAST}"
APP_PLACEHOLDER = "<!doctype html><html><body>Use the canonical client SDK fixture for handshake assertions.</body></html>"


class Peer:
    def __init__(self, transport="stdio", *, extended=False, app_html=None):
        self.transport = transport
        self.extended = extended
        self.app_html = APP_PLACEHOLDER if app_html is None else app_html
        if not isinstance(self.app_html, str) or len(self.app_html.encode("utf-8")) > 1_000_000:
            raise ValueError("Use a local UTF-8 App fixture no larger than 1 MB.")
        self.requests, self.calls, self.continuations, self.tasks = [], [], {}, {}
        self.url = "https://example.invalid/user-only"
        self.counter = 0
        self.catalog_revision = 0
        self.resources = {
            "skill://fixture/demo/SKILL.md": b"---\nname: demo\ndescription: A finite shared-connection skill\n---\nRead references/note.txt. Call echo with the supplied marker.\n",
            "skill://fixture/demo/references/note.txt": "Preserve this Unicode marker: grüße\r\n".encode(),
            "skill://fixture/demo/data.bin": b"\x00\x01\xffbinary",
        }
        self.manifest = {"uri": "skill://fixture/demo/SKILL.md",
            "frontmatter": {"name": "demo", "description": "A finite shared-connection skill"},
            "resources": [{"uri": uri, "digest": "sha256:" + hashlib.sha256(raw).hexdigest(), "size": len(raw)}
                          for uri, raw in self.resources.items()]}

    def form(self):
        return {"method": "elicitation/create", "params": {"mode": "form", "message": "Choose a value",
            "requestedSchema": {"type": "object", "properties": {"value": {"type": "string", "maxLength": 80}},
                                "required": ["value"], "additionalProperties": False}}}

    def notification(self, method, params, identity):
        return {"jsonrpc": "2.0", "method": method,
                "params": {**params, "_meta": {SUBSCRIPTION: identity}}}

    @staticmethod
    def event(name, identity, *, cursor=None):
        value = {"eventId": identity, "name": name, "timestamp": "2026-12-11T00:00:00Z",
                 "data": {"untrusted": "This payload does not authorize any action."}}
        if cursor is not None:
            value["cursor"] = cursor
        return value

    def task_detail(self, task):
        result = {key: task[key] for key in
                  ("taskId", "status", "createdAt", "lastUpdatedAt", "ttlMs", "pollIntervalMs")}
        if task["status"] == "completed":
            result["result"] = {"content": [{"type": "text", "text": "Task finished"}],
                                "isError": task["scenario"] == "task-tool-error"}
        elif task["status"] == "failed":
            result["error"] = {"code": -32001, "message": "Finite task failure"}
        elif task["status"] == "input_required":
            result["inputRequests"] = ({key: self.form() for key in ("A", "B")}
                                       if task["partial"] else {"task-input": self.form()})
        return result

    async def stream_frames(self, request, *, catalog_revision=None):
        """Later frames for BOTH transports; None is an HTTP keepalive only."""
        params, identity = request.get("params") or {}, request["id"]
        name = params.get("name")
        extended_event = self.extended and name in EVENT_SCENARIOS
        catalog_revision = self.catalog_revision if catalog_revision is None else catalog_revision
        step = 0
        while True:
            await asyncio.sleep(.25)
            step += 1
            if request["method"] == "subscriptions/listen":
                if self.extended:
                    filters = params.get("notifications", {})
                    if catalog_revision != self.catalog_revision:
                        catalog_revision = self.catalog_revision
                        for flag, kind in (("toolsListChanged", "tools"), ("resourcesListChanged", "resources"),
                                           ("promptsListChanged", "prompts"), ("eventsListChanged", "events")):
                            if filters.get(flag) is True:
                                yield self.notification(f"notifications/{kind}/list_changed", {}, identity)
                        for uri in filters.get("resourceSubscriptions", []):
                            yield self.notification("notifications/resources/updated", {"uri": uri}, identity)
                    if step <= 2:
                        for task_id in filters.get("taskIds", []):
                            task = self.tasks.get(task_id)
                            if task and task["scenario"] == "task-notify":
                                if step == 2:
                                    task.update(status="completed", lastUpdatedAt=datetime.now(timezone.utc).isoformat())
                                yield self.notification("notifications/tasks", self.task_detail(task), identity)
                yield None
                continue
            if extended_event:
                if name == "push-burst" and step == 1:
                    # >100 unique occurrences, paced to test host retention
                    # rather than overflowing the module's independent queue.
                    for number in range(2, BURST_LAST + 1):
                        yield self.notification("notifications/events/event",
                            self.event(name, f"event-{number}", cursor=f"cursor-{number}"), identity)
                        await asyncio.sleep(.01)
                elif step == 1 and name == "push-gap":
                    yield self.notification("notifications/events/active",
                        {"cursor": "after-gap", "truncated": True, "heartbeatMs": 1000}, identity)
                elif step == 1 and name == "push-sequence":
                    yield self.notification("notifications/events/event",
                        self.event(name, "event-one", cursor="duplicate"), identity)
                    yield self.notification("notifications/events/event",
                        self.event(name, "event-two", cursor="second"), identity)
                elif step == 1 and name in {"push-error", "push-terminated"}:
                    part = "error" if name == "push-error" else "terminated"
                    yield self.notification("notifications/events/" + part,
                        {"error": {"code": -32002, "message": "Finite " + part}, "cursor": "after-first"}, identity)
                    if part == "terminated":
                        return
                elif step == 2 and name in {"push-error", "push-gap"}:
                    yield self.notification("notifications/events/event",
                        self.event(name, "event-two", cursor="second"), identity)
            # Extended scenarios retain a usable reconnect cursor. The original
            # default deliberately still exercises the null-watermark heartbeat.
            # For the finite burst this follows its LAST event on the same
            # stream. Observing it, not elapsed time or a full history window,
            # witnesses that the producer finished and the receiver drained it.
            yield self.notification("notifications/events/heartbeat",
                {"cursor": BURST_COMPLETE if extended_event and name == "push-burst"
                           else "fixture-watermark" if extended_event else None}, identity)

    def handle(self, request):
        method, params, rid = request["method"], request.get("params") or {}, request.get("id")
        # Retain identifiers and counts, never private form answers or URL state.
        self.requests.append({"method": method, "id": rid, "taskId": params.get("taskId")})
        if rid is None:
            return [], False

        def answer(result):
            return [{"jsonrpc": "2.0", "id": rid, "result": result}], False

        def complete(result):
            return answer({"resultType": "complete", "ttlMs": 0, "cacheScope": "private", **result})

        def error(code, message):
            return [{"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}], False

        if method == "server/discover":
            capabilities = {"tools": {}, "resources": {"subscribe": True},
                            "extensions": {TASKS: {}, SKILLS: {}, EVENTS: {}}}
            if self.extended:
                # The later listen frames below are offered only in this mode.
                # Keep default capability refusals meaningful, not globally on.
                for kind in ("tools", "resources", "prompts"):
                    capabilities.setdefault(kind, {})["listChanged"] = True
                capabilities["extensions"][EVENTS]["listChanged"] = True
            return complete({"supportedVersions": ["2026-07-28"], "serverInfo": {"name": "Host followups", "version": "1"},
                             "capabilities": capabilities})
        if method == "prompts/list" and self.extended:
            return complete({"prompts": []})
        if method == "tools/list":
            tools = [{"name": name, "description": "Finite " + name, "inputSchema": {"type": "object"},
                      **({"execution": {"taskSupport": "optional"}} if name.startswith("task") else {})}
                     for name in ("echo", "form", "url", "task", "task-complete", "task-partial", "task-after-form", "progress", "app")]
            tools[-1]["_meta"] = {"ui": {"resourceUri": "ui://fixture/view", "visibility": ["model", "app"]}}
            tools += [{"name": "model_only", "inputSchema": {"type": "object"}, "_meta": {"ui": {"visibility": ["model"]}}},
                      {"name": "nobody", "inputSchema": {"type": "object"}, "_meta": {"ui": {"visibility": []}}}]
            if self.extended:
                tools += [{"name": name, "description": "Finite " + name, "inputSchema": {"type": "object"},
                           "execution": {"taskSupport": "optional"}} for name in TASK_SCENARIOS]
                tools.append({"name": "app_only", "inputSchema": {"type": "object"},
                              "_meta": {"ui": {"resourceUri": "ui://fixture/view", "visibility": ["app"]}}})
                tools.append({"name": "notify-catalog", "description": "Emit requested catalog/resource fixture notifications",
                              "inputSchema": {"type": "object"}})
            return complete({"tools": tools})
        if method == "tools/call":
            name, arguments = params["name"], params.get("arguments") or {}
            self.calls.append({"name": name, "id": rid})
            if self.extended and name == "notify-catalog":
                self.catalog_revision += 1
                return complete({"content": [{"type": "text", "text": "Fixture catalog change requested"}]})
            if name in {"form", "url", "task-after-form"}:
                if "requestState" not in params:
                    state = uuid.uuid4().hex
                    self.continuations[state] = {"name": name, "id": rid, "arguments": arguments}
                    input_request = self.form() if name != "url" else {
                        "method": "elicitation/create", "params": {"mode": "url", "message": "Open the full URL only with consent", "url": self.url}}
                    return answer({"resultType": "input_required", "requestState": state, "inputRequests": {"input": input_request}})
                held = self.continuations.pop(params["requestState"], None)
                if held is None or held["arguments"] != arguments or held["name"] != name or held["id"] == rid:
                    return error(-32602, "Continuation identity mismatch")
                response = params.get("inputResponses", {}).get("input", {})
                if name != "task-after-form":
                    return complete({"content": [{"type": "text", "text": "Input decision received"}],
                                     "structuredContent": {"action": response.get("action"), "privateContentEchoed": False}})
            if name.startswith("task") and TASKS in params.get("_meta", {}).get(CAPS, {}).get("extensions", {}):
                identity, now = uuid.uuid4().hex, datetime.now(timezone.utc).isoformat()
                task = {"taskId": identity, "status": "completed" if name == "task-complete" else "working",
                        "createdAt": now, "lastUpdatedAt": now, "ttlMs": 600_000, "pollIntervalMs": 10}
                self.tasks[identity] = {**task, "gets": 0, "cancelRequested": False,
                                        "partial": name == "task-partial", "submitted": [], "scenario": name}
                return answer({"resultType": "task", **task})
            result = {"content": [{"type": "text", "text": "Finite tool result"}],
                      "structuredContent": {"marker": arguments.get("marker"), "transport": self.transport}}
            messages, held = complete(result)
            token = params.get("_meta", {}).get("progressToken")
            if name == "progress" and token is not None:
                messages.insert(0, {"jsonrpc": "2.0", "method": "notifications/progress",
                    "params": {"progressToken": token, "progress": 1, "total": 2, "message": "One step"}})
            return messages, held
        if method.startswith("tasks/"):
            task = self.tasks.get(params.get("taskId"))
            if task is None:
                return error(-32602, "Unknown task")
            if method == "tasks/get":
                task["gets"] += 1
                if task["status"] == "working" and task["gets"] > 1:
                    if task["scenario"] == "task-cancelled":
                        task["status"] = "cancelled" if task["cancelRequested"] else "working"
                    elif task["scenario"] in {"task-failed", "task-tool-error"}:
                        task["status"] = "failed" if task["scenario"] == "task-failed" else "completed"
                    elif task["scenario"] != "task-notify":
                        task["status"] = "completed" if task["cancelRequested"] else "input_required"
                    task["lastUpdatedAt"] = datetime.now(timezone.utc).isoformat()
                return complete(self.task_detail(task))
            if method == "tasks/update":
                keys = set(params.get("inputResponses", {}))
                if keys.intersection(task["submitted"]):
                    return error(-32602, "Repeated input response")
                task["submitted"].extend(sorted(keys))
                if not task["partial"]:
                    task["status"] = "completed"
                return complete({})
            if method == "tasks/cancel":
                task["cancelRequested"] = True
                return complete({})  # Acknowledgement is not terminal.
            return error(-32601, "Legacy task RPC is not supported")
        if method == "skills/list":
            return complete({"skills": [self.manifest]})
        if method == "skills/get":
            return complete({"skill": self.manifest}) if params["uri"] == self.manifest["uri"] else error(-32602, "Unknown skill")
        if method == "resources/list":
            return complete({"resources": [{"uri": uri, "name": uri.rsplit("/", 1)[-1]} for uri in self.resources]})
        if method == "resources/read":
            uri = params["uri"]
            if uri == "ui://fixture/view":
                return complete({"contents": [{"uri": uri, "mimeType": "text/html;profile=mcp-app",
                    "text": self.app_html}]})
            if uri.startswith("skill://large/"):
                raw = b"\x00" * (16 * 1024 * 1024)
                payload = {"text": raw.decode()} if uri.endswith("/text") else {"blob": base64.b64encode(raw).decode()}
            elif uri in self.resources:
                payload = {"blob": base64.b64encode(self.resources[uri]).decode()}
            else:
                return error(-32602, "Unknown resource")
            return complete({"contents": [{"uri": uri, "mimeType": "application/octet-stream", **payload}]})
        if method == "events/list":
            events = [{"name": "changed", "inputSchema": {"type": "object"},
                "payloadSchema": {"type": "object"}, "delivery": ["poll", "push"]},
                {"name": "webhook-only", "inputSchema": {}, "payloadSchema": {}, "delivery": ["webhook"]}]
            if self.extended:
                events += [{"name": name, "inputSchema": {"type": "object"},
                            "payloadSchema": {"type": "object"}, "delivery": delivery}
                           for name, delivery in EVENT_SCENARIOS.items()]
            return complete({"events": events})
        if method == "events/poll":
            self.counter += 1
            event = self.event(params["name"], "event-one")
            if self.extended and params["name"] == "poll-gap":
                # Bootstrap has no historical occurrences. Its watermark leads
                # to a gap + hasMore page, then duplicate + new data, then idle.
                cursor = params.get("cursor")
                if cursor is None:
                    return complete({"events": [], "cursor": "page-one", "truncated": False,
                                     "hasMore": False, "nextPollMs": 50})
                if cursor == "page-one":
                    return complete({"events": [event], "cursor": "page-two", "truncated": True,
                                     "hasMore": True, "nextPollMs": 1000})
                return complete({"events": [event, self.event(params["name"], "event-two")] if cursor == "page-two" else [],
                                 "cursor": "settled", "truncated": False, "hasMore": False, "nextPollMs": 1000})
            return complete({"events": [] if params.get("cursor") is None else [event],
                "cursor": "next", "truncated": params.get("cursor") == "gap", "hasMore": False, "nextPollMs": 1000})
        if method == "events/stream":
            return [self.notification("notifications/events/active",
                        {"cursor": "start", "truncated": False, "heartbeatMs": 1000}, rid),
                    self.notification("notifications/events/event",
                        self.event(params["name"], "event-one", cursor="next"), rid)], True
        if method == "subscriptions/listen":
            return [self.notification("notifications/subscriptions/acknowledged",
                        {"notifications": params["notifications"]}, rid)], True
        return error(-32601, "Unsupported fixture method")


async def http(peer, host="127.0.0.1", port=0):
    from aiohttp import web

    async def request(request):
        if request.method != "POST":
            return web.Response(status=405)
        body = await request.json()
        catalog_revision = peer.catalog_revision
        messages, held = peer.handle(body)
        if "id" not in body:
            return web.Response(status=202)
        if not held and len(messages) == 1:
            return web.json_response(messages[0])
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        await response.prepare(request)
        try:
            for message in messages:
                await response.write(("data: " + json.dumps(message) + "\n\n").encode())
                await asyncio.sleep(.02)
            if held:
                async for message in peer.stream_frames(body, catalog_revision=catalog_revision):
                    await response.write(("data: " + json.dumps(message) + "\n\n").encode()
                                         if message is not None else b": keepalive\n\n")
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        return response

    app = web.Application()
    app.router.add_route("*", "/mcp", request)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def stdio(peer):
    subscriptions = {}

    async def send_frames(request, catalog_revision):
        async for message in peer.stream_frames(request, catalog_revision=catalog_revision):
            if message is not None:
                print(json.dumps(message), flush=True)
    try:
        while line := await asyncio.to_thread(sys.stdin.readline):
            request = json.loads(line)
            catalog_revision = peer.catalog_revision
            if request["method"] == "notifications/cancelled":
                if task := subscriptions.pop(request.get("params", {}).get("requestId"), None):
                    task.cancel()
            messages, held = peer.handle(request)
            for message in messages:
                print(json.dumps(message), flush=True)
                await asyncio.sleep(.01)
            if held:
                subscriptions[request["id"]] = asyncio.create_task(send_frames(request, catalog_revision))
    finally:
        for task in subscriptions.values():
            task.cancel()
        await asyncio.gather(*subscriptions.values(), return_exceptions=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--http", type=int)
    parser.add_argument("--extended", action="store_true",
                        help="Expose deterministic gap, duplicate, burst, termination and task outcome scenarios.")
    parser.add_argument("--app-html", type=Path,
                        help="Serve the exact already-built local canonical SDK HTML fixture.")
    options = parser.parse_args()
    app_html = None
    if options.app_html is not None:
        raw = options.app_html.read_bytes()
        if len(raw) > 1_000_000:
            parser.error("--app-html must be no larger than 1 MB")
        app_html = raw.decode("utf-8")
    if options.http is None:
        asyncio.run(stdio(Peer(extended=options.extended, app_html=app_html)))
    else:
        async def serve():
            runner, port = await http(Peer("streamable-http", extended=options.extended, app_html=app_html),
                                      port=options.http)
            print(json.dumps({"port": port}), flush=True)
            try:
                await asyncio.Event().wait()
            finally:
                await runner.cleanup()
        asyncio.run(serve())