"""Unmocked tests for Sandbox VM guest-Reach UDS bridge, EE3 staging/export, and placement/verification wiring."""
from __future__ import annotations

import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import socketserver
import stat
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from amplifier_web import deliverable_verification as dv
from amplifier_web import execution_placement as placement
from amplifier_web import sandbox_guest_reach as sgr
from amplifier_web.errors import AppError
from amplifier_web.service import AppService
from amplifier_web.smart_tools import SmartToolsManager

_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX AF_UNIX / O_NOFOLLOW test")


class _UnixReachServer:
    """Real AF_UNIX HTTP server implementing the Reach v0.6.10 /health and /call wire contract."""

    def __init__(
        self,
        *,
        token: str = "test-guest-reach-secret-token-987654",
        target_port: int = 7331,
        sock_mode: int = 0o600,
        page_text_after_click: str = "Count: 1",
        on_call: Any = None,
        oversized_response: bool = False,
        stream_oversized_response: bool = False,
        echo_token_in_error: bool = False,
    ) -> None:
        self.token = token
        self.target_port = target_port
        self.page_text_after_click = page_text_after_click
        self.on_call = on_call
        self.oversized_response = oversized_response
        self.stream_oversized_response = stream_oversized_response
        self.echo_token_in_error = echo_token_in_error
        self.requests: list[dict[str, Any]] = []
        self._pages: dict[str, dict[str, Any]] = {}
        self._seq = 0

        # Short temp dir avoids macOS 104-byte AF_UNIX path limit.
        self._tmpdir = Path(tempfile.mkdtemp(prefix="sgr-"))
        self.socket_path = self._tmpdir / "reach.sock"
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, body: Any) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                host = self.headers.get("Host", "")
                if host != f"127.0.0.1:{parent.target_port}":
                    self._send_json(403, {"error": {"code": "host_rejected", "message": f"Bad Host: {host}"}})
                    return
                if self.path == "/health":
                    self._send_json(
                        200,
                        {
                            "name": "Amplifier Reach",
                            "version": "0.6.10",
                            "device_id": "guest-dev-1",
                            "protocol": {"name": "amplifier-reach", "version": 1},
                        },
                    )
                    return
                self._send_json(404, {"error": {"code": "not_found", "message": "Not found"}})

            def do_POST(self) -> None:  # noqa: N802
                host = self.headers.get("Host", "")
                auth = self.headers.get("Authorization", "")
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw_body.decode("utf-8"))
                parent.requests.append({
                    "path": self.path,
                    "host": host,
                    "authorization": auth,
                    "body": payload,
                })
                if host != f"127.0.0.1:{parent.target_port}":
                    self._send_json(403, {"error": {"code": "host_rejected", "message": "Wrong Host header"}})
                    return
                if auth != f"Bearer {parent.token}":
                    self._send_json(403, {"error": {"code": "unauthorized", "message": "Invalid bearer token"}})
                    return
                if self.path != "/call":
                    self._send_json(404, {"error": {"code": "not_found", "message": "Unknown endpoint"}})
                    return

                if parent.oversized_response:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(sgr.MAX_RESPONSE_BYTES + 1024))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                if parent.stream_oversized_response:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    chunk = b"x" * (1024 * 1024)
                    try:
                        for _ in range((sgr.MAX_RESPONSE_BYTES // len(chunk)) + 2):
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    except OSError:
                        pass
                    return

                if parent.echo_token_in_error:
                    self._send_json(
                        409,
                        {"error": {"code": "boom", "message": f"failed with secret {parent.token}"}},
                    )
                    return

                method = payload.get("method")
                params = payload.get("params") or {}
                if callable(parent.on_call):
                    custom = parent.on_call(method, params)
                    if custom is not None:
                        status, result = custom
                        self._send_json(status, result)
                        return

                status, result = parent._handle_method(method, params)
                self._send_json(status, result)

        class _ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            daemon_threads = True

        self._server = _ThreadingUnixHTTPServer(str(self.socket_path), Handler)
        os.chmod(self.socket_path, sock_mode)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def _handle_method(self, method: str, params: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if method == "system.info":
            return 200, {
                "name": "Amplifier Reach",
                "version": "0.6.10",
                "device_id": "guest-dev-1",
                "access_mode": "full-computer",  # intentionally full in guest to test browser-only clamping
                "protocol": {"name": "amplifier-reach", "version": 1},
            }
        if method == "system.capabilities":
            return 200, {
                "access_mode": "full-computer",
                "browser": {"available": True},
                "native": {"available": False},
            }
        if method == "browser.profiles":
            return 200, []
        if method == "control.stop":
            return 200, {"status": "stopped", "scope": params.get("scope", "device"), "reason": "human_requested"}
        if method == "browser.open":
            self._seq += 1
            page_id = f"guest-page-{self._seq}"
            target = {
                "kind": "browser",
                "id": page_id,
                "page_id": page_id,
                "url": params.get("url", ""),
                "owned": True,
                "headless": True,
            }
            self._pages[page_id] = {"target": target, "title": "Guest App", "text": "Count: 0", "closed": False}
            return 200, {
                "request_id": f"req-open-{self._seq}",
                "device_id": "guest-dev-1",
                "result": {"status": "completed", "target": target},
            }
        if method == "browser.observe":
            target = params.get("target") or {}
            page = self._pages.get(str(target.get("id") or ""), {"target": target, "title": "", "text": ""})
            result: dict[str, Any] = {
                "status": "completed",
                "target": page["target"],
                "title": page["title"],
                "text": page["text"],
                "work": {"incarnation": "inc-1", "generations": {"device": 1}},
            }
            if params.get("screenshot"):
                result["image"] = {"base64": "iVBORw0KGgo=", "mime_type": "image/png"}
            return 200, {"request_id": "req-obs", "device_id": "guest-dev-1", "result": result}
        if method == "browser.action":
            target = params.get("target") or {}
            page = self._pages.get(str(target.get("id") or ""))
            action = params.get("action")
            if action == "eval":
                expr = str((params.get("params") or {}).get("expression") or "")
                res_val: Any = 0 if "window.addEventListener" in expr else []
                return 200, {
                    "request_id": "req-eval",
                    "device_id": "guest-dev-1",
                    "result": {"status": "completed", "target": target, "result": res_val},
                }
            if action == "console":
                return 200, {
                    "request_id": "req-console",
                    "device_id": "guest-dev-1",
                    "result": {
                        "status": "completed",
                        "target": target,
                        "pageerror_captured": True,
                        "errors_dropped": 0,
                        "entries": [],
                    },
                }
            if action == "click" and page is not None:
                page["text"] = self.page_text_after_click
                return 200, {
                    "request_id": "req-click",
                    "device_id": "guest-dev-1",
                    "result": {"status": "completed", "target": page["target"]},
                }
            if action == "query":
                return 200, {
                    "request_id": "req-query",
                    "device_id": "guest-dev-1",
                    "result": {"status": "completed", "target": target, "result": {"matched": True, "count": 1}},
                }
            return 200, {
                "request_id": "req-act",
                "device_id": "guest-dev-1",
                "result": {"status": "completed", "target": target},
            }
        if method == "browser.close":
            target = params.get("target") or {}
            page = self._pages.get(str(target.get("id") or ""))
            if page is not None:
                page["closed"] = True
            return 200, {"request_id": "req-close", "device_id": "guest-dev-1", "result": {"status": "completed"}}
        return 400, {"error": {"code": "unknown_method", "message": f"Unknown method {method}"}}

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            self.socket_path.unlink(missing_ok=True)
        try:
            self._tmpdir.rmdir()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 1. Real AF_UNIX HTTP transport, socket validation, method allowlist, token hygiene
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_guest_reach_bridge_real_uds_transport_allowlist_and_token_hygiene(tmp_path):
    secret = "super-secret-guest-bearer-token-xyz987"
    srv = _UnixReachServer(token=secret, target_port=7331)
    try:
        bridge = sgr.GuestReachBridge(
            device_id="sandbox-vm-alpha",
            socket_path=srv.socket_path,
            token=secret,
            target_port=7331,
            instance_id="inst-alpha",
            owner="unified-test",
        )
        # Observed readiness and VM isolation default to False until probed / explicitly derived.
        assert bridge.browser_ready is False
        assert bridge.vm_isolated is False

        # Token MUST NEVER appear in repr() or summary().
        assert secret not in repr(bridge)
        assert secret not in json.dumps(bridge.summary())

        # Real HTTP-over-UDS call verifies Host header, Bearer auth, and MCP image extraction.
        opened = await bridge.call_method("browser.open", {"url": "file:///workspace/app.html", "headless": True})
        assert opened["isError"] is False
        assert srv.requests[-1]["host"] == "127.0.0.1:7331"
        assert srv.requests[-1]["authorization"] == f"Bearer {secret}"
        assert srv.requests[-1]["body"]["method"] == "browser.open"

        observed = await bridge.call_method(
            "browser.observe",
            {"target": opened["structuredContent"]["result"]["target"], "screenshot": True},
        )
        assert observed["isError"] is False
        assert any(block.get("type") == "image" and block.get("mimeType") == "image/png" for block in observed["content"])

        # probe_readiness clamps access_mode to browser-only and updates observed browser_ready.
        readiness = await bridge.probe_readiness()
        assert readiness["ready"] is True
        assert bridge.browser_ready is True
        assert readiness["device"]["access_mode"] == "browser-only"
        assert readiness["capabilities"]["access_mode"] == "browser-only"

        # interrupt() dispatches Reach v0.6.10 control.stop over POST /call.
        stopped = await bridge.interrupt("task:t-123")
        assert stopped["isError"] is False
        assert srv.requests[-1]["body"]["method"] == "control.stop"
        assert srv.requests[-1]["body"]["params"] == {"scope": "task:t-123"}

        # browser-only refuses desktop/screen/keyboard/mouse/shell/fs/file/process/handoff fail-closed.
        calls_before = len(srv.requests)
        for forbidden in (
            "desktop.observe",
            "desktop.targets",
            "screen.capture",
            "keyboard.type",
            "mouse.click",
            "shell.exec",
            "fs.read",
            "file.write",
            "files.read",
            "process.start",
            "native.request_permissions",
            "caller.handoff",
        ):
            with pytest.raises(AppError) as exc_info:
                await bridge.call_method(forbidden, {})
            assert exc_info.value.status == 403
            assert exc_info.value.code == "access_denied"
        assert len(srv.requests) == calls_before

        # Token is redacted even when guest error message echoes it.
        srv.echo_token_in_error = True
        err_env = await bridge.call_method("browser.targets", {})
        assert err_env["isError"] is True
        assert secret not in json.dumps(err_env)
        assert "[redacted]" in err_env["structuredContent"]["message"]
        srv.echo_token_in_error = False

        # Oversized Content-Length and oversized streaming responses are rejected.
        srv.oversized_response = True
        with pytest.raises(AppError) as exc_cl:
            await bridge.call_method("browser.targets", {})
        assert exc_cl.value.code == "response_too_large"
        srv.oversized_response = False

        srv.stream_oversized_response = True
        with pytest.raises(AppError) as exc_stream:
            await bridge.call_method("browser.targets", {})
        assert exc_stream.value.code == "response_too_large"
        srv.stream_oversized_response = False
    finally:
        srv.close()


@_POSIX_ONLY
def test_guest_reach_bridge_socket_validation_rejects_bad_permissions_and_symlinks(tmp_path):
    # 1. Group/world-readable 0644 socket is rejected.
    srv_bad_perm = _UnixReachServer(sock_mode=0o644)
    try:
        with pytest.raises(ValueError, match="private permissions"):
            sgr.GuestReachBridge(device_id="sb-1", socket_path=srv_bad_perm.socket_path, token="tok-1")
    finally:
        srv_bad_perm.close()

    # 2. Symlink to a valid 0600 socket is rejected.
    srv_good = _UnixReachServer(sock_mode=0o600)
    try:
        link = srv_good.socket_path.parent / "link.sock"
        link.symlink_to(srv_good.socket_path)
        try:
            with pytest.raises(ValueError, match="symbolic link"):
                sgr.GuestReachBridge(device_id="sb-link", socket_path=link, token="tok-1")
        finally:
            link.unlink(missing_ok=True)
    finally:
        srv_good.close()

    # 3. Regular file (not a socket) is rejected.
    regular = tmp_path / "not-a-socket"
    regular.write_text("hi")
    regular.chmod(0o600)
    with pytest.raises(ValueError, match="Unix domain socket"):
        sgr.GuestReachBridge(device_id="sb-reg", socket_path=regular, token="tok-1")

    # 4. Relative path is rejected.
    with pytest.raises(ValueError, match="absolute"):
        sgr.GuestReachBridge(device_id="sb-rel", socket_path="relative.sock", token="tok-1")


@_POSIX_ONLY
def test_attach_sandbox_guest_reach_registers_and_detaches_cleanly(monkeypatch):
    srv = _UnixReachServer(token="attached-secret-token-123")
    closed = {"count": 0}

    class _FakeReachBridge:
        local_socket = srv.socket_path

        def close(self) -> None:
            closed["count"] += 1

    fake_engine = SimpleNamespace(
        open_reach_bridge=lambda identity, connect_timeout=5.0: _FakeReachBridge(),
    )

    from sandbox_computer.engines import reach_bridge as sb_rb

    monkeypatch.setattr(
        sb_rb,
        "read_guest_reach_connection",
        lambda engine, identity, **kw: {"token": "attached-secret-token-123", "device_id": "guest-dev-1"},
    )

    registered: dict[str, Any] = {}
    unreg_expected: list[Any] = []

    def _unregister(did: str, *, expected: Any = None) -> bool:
        unreg_expected.append(expected)
        if expected is not None and registered.get(did) is not expected:
            return False
        registered.pop(did, None)
        return True

    fake_computers = SimpleNamespace(
        register_guest_bridge=lambda b: registered.__setitem__(b.device_id, b) or b.device_id,
        unregister_guest_bridge=_unregister,
    )

    try:
        with sgr.attach_sandbox_guest_reach(
            fake_computers,
            engine=fake_engine,
            instance_id="vm-42",
            owner="owner-1",
            accelerator="hvf",
            session_id="sess-42",
            target_port=7331,
            health_timeout=5.0,
        ) as attachment:
            assert attachment.device_id == "sandbox-vm-vm-42"
            assert attachment.health["version"] == "0.6.10"
            assert attachment.readiness is not None and attachment.readiness["ready"] is True
            assert attachment.bridge.browser_ready is True
            assert attachment.bridge.vm_isolated is True
            assert attachment.bridge.session_id == "sess-42"
            assert "sandbox-vm-vm-42" in registered
        assert unreg_expected == [attachment.bridge]
        assert "sandbox-vm-vm-42" not in registered
        assert closed["count"] == 1
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 2. Computers registration: invisible in picker (EE1), callable & interruptible
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_computers_guest_bridge_hidden_from_picker_but_callable_and_interruptible(tmp_path):
    srv = _UnixReachServer(token="computers-bridge-token")
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        if app.smart_tools is None:
            app.smart_tools = SmartToolsManager(app)
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]

        # Pre-register one real local computer row so we verify len(local_ready) == 1 stays intact.
        app.smart_tools.state["servers"].append({
            "id": "local-reach-1",
            "name": "This Mac",
            "integration": "amplifier-reach",
            "reachLocal": True,
            "connectionState": "ready",
            "tools": [],
        })

        bridge = sgr.GuestReachBridge(
            device_id="sandbox-vm-disp-1",
            socket_path=srv.socket_path,
            token="computers-bridge-token",
            disposable=True,
        )
        app.computers.register_guest_bridge(bridge)

        # EE1: disposable Sandbox VM NEVER appears in user-facing Computers picker or rows().
        assert [row["id"] for row in app.computers.rows()] == ["local-reach-1"]
        projected = app.computers.project(sid)
        assert [d["id"] for d in projected["devices"]] == ["local-reach-1"]
        # Single local auto-selection stays 100% preserved.
        assert app.computers.selected(sid, {}) == "local-reach-1"

        # Collision with an existing configured computer ID is refused.
        colliding = sgr.GuestReachBridge(
            device_id="local-reach-1",
            socket_path=srv.socket_path,
            token="computers-bridge-token",
        )
        with pytest.raises(ValueError, match="collides"):
            app.computers.register_guest_bridge(colliding)

        # Direct Computers.call() and Computers.probe_readiness() dispatch over UDS.
        readiness = await app.computers.probe_readiness("sandbox-vm-disp-1")
        assert readiness["ready"] is True

        # guard= executes BEFORE any UDS I/O.
        calls_before = len(srv.requests)
        with pytest.raises(AppError, match="guarded"):
            await app.computers.call(
                "sandbox-vm-disp-1",
                "browser.targets",
                {},
                guard=lambda: (_ for _ in ()).throw(AppError("guarded", 409)),
            )
        assert len(srv.requests) == calls_before

        # Computers.interrupt(sid) sends control.stop to the guest bridge when active.
        app.computers.running[sid] = {
            asyncio.current_task(): {
                "taskId": "task-guest-99",
                "deviceId": "sandbox-vm-disp-1",
                "epoch": 0,
                "target": {},
            }
        }
        interrupt_res = await app.computers.interrupt(sid)
        assert interrupt_res["state"] == "interrupted"
        assert srv.requests[-1]["body"]["method"] == "control.stop"
        assert srv.requests[-1]["body"]["params"] == {"scope": "task:task-guest-99"}

        # Unregister clears bridge and readiness.
        assert app.computers.unregister_guest_bridge("sandbox-vm-disp-1") is bridge
        assert app.computers.guest_bridge("sandbox-vm-disp-1") is None
        assert "sandbox-vm-disp-1" not in app.computers.readiness
    finally:
        await app.close()
        srv.close()


# ---------------------------------------------------------------------------
# 3. execution_placement ordering and passive socket validation
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_execution_placement_verify_web_prefers_separate_then_sandbox_then_personal(tmp_path):
    srv = _UnixReachServer(token="placement-tok")
    try:
        bridge = sgr.GuestReachBridge(
            device_id="sandbox-vm-place-1",
            socket_path=srv.socket_path,
            token="placement-tok",
            instance_id="inst-place-1",
            browser_ready=True,
            vm_isolated=True,
            disposable=True,
            network_policy="internet-only",
        )

        # Both separate_browser AND sandbox_vm ready -> verify_web picks separate_browser;
        # clean_install picks sandbox_vm; untrusted_file refuses internet-only!
        both_app = SimpleNamespace(
            data_dir=tmp_path,
            computers=SimpleNamespace(
                guest_bridges=lambda: (bridge,),
                rows=lambda: [{"id": "sep-1", "reachLocal": True, "connectionState": "ready"}],
                project=lambda _sid=None: {
                    "devices": [{
                        "id": "sep-1",
                        "state": "ready",
                        "accessMode": "browser-only",
                        "browserReady": True,
                        "desktopReady": False,
                    }]
                },
            ),
        )
        inv_both = placement.resolve_local_surfaces(both_app)
        assert inv_both["surfaces"]["sandbox_vm"]["available"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["status"] == "ready"
        assert inv_both["surfaces"]["sandbox_vm"]["socketReady"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["browserReady"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["vmIsolated"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["deviceId"] == "sandbox-vm-place-1"
        assert placement.recommend_surface("verify_web", inv_both)["surface"] == "separate_browser"
        assert placement.recommend_surface("clean_install", inv_both)["surface"] == "sandbox_vm"
        assert placement.recommend_surface("untrusted_file", inv_both) is None
        assert srv.requests == []  # Passive read: ZERO network I/O!

        # Without separate_browser, verify_web prefers sandbox_vm over personal_computer.
        inv_no_sep = {
            "surfaces": {
                "separate_browser": {"available": False, "status": "unavailable"},
                "host_docker": {"available": False, "status": "unavailable"},
                "sandbox_vm": {
                    "available": True,
                    "status": "ready",
                    "socketReady": True,
                    "browserReady": True,
                    "deviceId": "sandbox-vm-place-1",
                    "vmIsolated": True,
                    "disposable": True,
                    "networkPolicy": "none",
                },
                "personal_computer": {
                    "available": True,
                    "status": "ready",
                    "browserReady": True,
                    "desktopReady": True,
                    "deviceId": "personal-1",
                },
            }
        }
        assert placement.recommend_surface("verify_web", inv_no_sep)["surface"] == "sandbox_vm"
        assert placement.recommend_surface("untrusted_file", inv_no_sep)["surface"] == "sandbox_vm"

        # If socket becomes world-readable (0644), passive placement immediately drops sandbox_vm.
        os.chmod(srv.socket_path, 0o644)
        inv_bad_perm = placement.resolve_local_surfaces(both_app)
        assert inv_bad_perm["surfaces"]["sandbox_vm"]["available"] is False
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 4. Bounded workspace staging (EE3)
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_stage_workspace_files_validates_paths_secrets_symlinks_and_bounds(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "index.html").write_text("<html><body>Hi</body></html>", encoding="utf-8")
    (ws / "assets").mkdir()
    (ws / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    uploaded: list[tuple[Path, str]] = []
    receipt = sgr.stage_workspace_files(
        ws,
        ["index.html", "assets/app.js"],
        stage_id="stage-demo_1",
        transfer_fn=lambda src, dst: uploaded.append((src, dst)),
    )
    assert receipt["stageId"] == "stage-demo_1"
    assert receipt["guestRoot"] == "/workspace/stage-demo_1"
    assert len(receipt["files"]) == 2
    assert uploaded == [
        (ws.resolve() / "index.html", "/workspace/stage-demo_1/index.html"),
        (ws.resolve() / "assets" / "app.js", "/workspace/stage-demo_1/assets/app.js"),
    ]
    expected_sha = hashlib.sha256(b"<html><body>Hi</body></html>").hexdigest()
    assert receipt["files"][0]["sha256"] == expected_sha
    assert receipt["totalBytes"] == len(b"<html><body>Hi</body></html>") + len(b"console.log('ok');")

    # Reject traversal, absolute paths, backslashes, NUL, duplicates, bad stage_id.
    for bad in (
        "../outside.html",
        "assets/../index.html",
        "/etc/passwd",
        "assets\\app.js",
        "index.html\x00.txt",
        "./index.html",
        "assets/",
    ):
        with pytest.raises(ValueError):
            sgr.stage_workspace_files(ws, [bad], transfer_fn=lambda *_: None)

    with pytest.raises(ValueError, match="Duplicate"):
        sgr.stage_workspace_files(ws, ["index.html", "index.html"], transfer_fn=lambda *_: None)

    with pytest.raises(ValueError, match="stage_id"):
        sgr.stage_workspace_files(ws, ["index.html"], stage_id="../bad", transfer_fn=lambda *_: None)

    # Reject ALL EE3 credential/secret files and directories.
    secret_paths = [
        ".env",
        ".env.local",
        "config/.env.production",
        "keys.env",
        "server.pem",
        "private.key",
        "cert.p12",
        "bundle.pfx",
        "id_rsa",
        "id_rsa.pub",
        "id_ed25519",
        "id_ed25519.pub",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".git/config",
        ".ssh/config",
        ".aws/credentials",
        ".gnupg/secring.gpg",
        ".docker/config.json",
        "credentials.json",
        "my_secret_tokens.json",
        "app/SecretDir/data.txt",
    ]
    for sec in secret_paths:
        with pytest.raises(ValueError, match="forbidden"):
            sgr.stage_workspace_files(ws, [sec], transfer_fn=lambda *_: None)

    # Reject symlinks escaping workspace (both leaf file symlink AND intermediate dir symlink).
    outside = tmp_path / "outside.txt"
    outside.write_text("outside-secret")
    (ws / "escape.html").symlink_to(outside)
    with pytest.raises(ValueError, match="Cannot stage"):
        sgr.stage_workspace_files(ws, ["escape.html"], transfer_fn=lambda *_: None)

    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    (outside_dir / "leak.html").write_text("leak")
    (ws / "linked_dir").symlink_to(outside_dir)
    with pytest.raises(ValueError, match="Cannot stage"):
        sgr.stage_workspace_files(ws, ["linked_dir/leak.html"], transfer_fn=lambda *_: None)

    # Enforce per-file 4 MiB cap (zero uploads attempted).
    big = ws / "big.bin"
    big.write_bytes(b"a" * (sgr.MAX_FILE_BYTES + 1))
    called = []
    with pytest.raises(ValueError, match="exceeds maximum size"):
        sgr.stage_workspace_files(ws, ["index.html", "big.bin"], transfer_fn=lambda s, d: called.append((s, d)))
    assert called == []

    # Enforce 32 MiB aggregate cap BEFORE uploading anything (9 x 4 MiB = 36 MiB > 32 MiB).
    chunk_files = []
    for i in range(9):
        name = f"chunk_{i}.bin"
        (ws / name).write_bytes(b"z" * sgr.MAX_FILE_BYTES)
        chunk_files.append(name)
    with pytest.raises(ValueError, match="Total staged file size"):
        sgr.stage_workspace_files(ws, chunk_files, transfer_fn=lambda s, d: called.append((s, d)))
    assert called == []

    # Enforce 64-file count cap.
    with pytest.raises(ValueError, match="between 1 and 64"):
        sgr.stage_workspace_files(ws, [f"f{i}.txt" for i in range(65)], transfer_fn=lambda *_: None)


# ---------------------------------------------------------------------------
# 5. Bounded guest artifact export (EE3)
# ---------------------------------------------------------------------------


@_POSIX_ONLY
def test_export_guest_artifacts_enforces_scope_atomic_0600_no_overwrite_and_bounds(tmp_path):
    export_root = tmp_path / "exports"
    payload = b'{"status":"ok","items":[1,2,3]}'
    expected_sha = hashlib.sha256(payload).hexdigest()

    # 1. Valid export with raw bytes -> atomic 0600 file + verified SHA-256.
    res = sgr.export_guest_artifacts(
        ["/workspace/reports/summary.json"],
        export_root,
        transfer_fn=lambda gp: payload,
    )
    out_file = export_root / "reports" / "summary.json"
    assert out_file.is_file()
    assert out_file.read_bytes() == payload
    assert stat.S_IMODE(out_file.lstat().st_mode) == 0o600
    assert res["files"][0]["sha256"] == expected_sha
    assert res["files"][0]["hostPath"] == str(out_file)
    assert res["totalBytes"] == len(payload)

    # 2. Refuses overwriting existing host file (O_EXCL).
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        sgr.export_guest_artifacts(
            ["/workspace/reports/summary.json"],
            export_root,
            transfer_fn=lambda gp: b"overwrite-attempt",
        )
    assert out_file.read_bytes() == payload

    # 3. Supports QGA transfer dict with data + SHA-256 verification (and rejects dead artifact-path dicts).
    res_prov = sgr.export_guest_artifacts(
        ["/workspace/reports/from-prov.json"],
        export_root,
        transfer_fn=lambda gp: {"data": payload, "sha256": expected_sha},
    )
    assert Path(res_prov["files"][0]["hostPath"]).read_bytes() == payload

    # Detects SHA-256 mismatch in transfer dict and writes nothing.
    with pytest.raises(ValueError, match="SHA-256 verification"):
        sgr.export_guest_artifacts(
            ["/workspace/reports/corrupt.json"],
            export_root,
            transfer_fn=lambda gp: {"data": payload, "sha256": "0" * 64},
        )
    assert not (export_root / "reports" / "corrupt.json").exists()

    # Rejects unsupported dict results without inline data bytes, and fails cleanly when transfer_fn is missing.
    with pytest.raises(ValueError, match="Unsupported export transfer result"):
        sgr.export_guest_artifacts(
            ["/workspace/reports/unsupported.json"],
            export_root,
            transfer_fn=lambda gp: {"artifact": str(tmp_path / "unused"), "sha256": expected_sha},
        )
    with pytest.raises(ValueError, match="No transfer_fn configured"):
        sgr.export_guest_artifacts(["/workspace/reports/no-fn.json"], export_root, transfer_fn=None)
    stage_ws = tmp_path / "stage-no-fn"
    stage_ws.mkdir()
    (stage_ws / "index.html").write_text("ok", encoding="utf-8")
    with pytest.raises(ValueError, match="No transfer_fn configured"):
        sgr.stage_workspace_files(stage_ws, ["index.html"], transfer_fn=None)

    # 4. Rejects paths outside /workspace/ and traversal.
    for bad in ("/etc/passwd", "/workspace/../etc/passwd", "/workspace/", "workspace/a.txt", "/workspace/a\\b"):
        with pytest.raises(ValueError):
            sgr.export_guest_artifacts([bad], export_root, transfer_fn=lambda gp: b"x")

    # 5. Refuses symlinked export_root, symlinked subdir, and symlinked leaf target.
    real_other = tmp_path / "other"
    real_other.mkdir()
    sym_root = tmp_path / "sym-export-root"
    sym_root.symlink_to(real_other)
    with pytest.raises(ValueError, match="symbolic link"):
        sgr.export_guest_artifacts(["/workspace/a.txt"], sym_root, transfer_fn=lambda gp: b"x")

    (export_root / "symdir").symlink_to(real_other)
    with pytest.raises(ValueError, match="Cannot safely write"):
        sgr.export_guest_artifacts(["/workspace/symdir/a.txt"], export_root, transfer_fn=lambda gp: b"x")

    (export_root / "symleaf.txt").symlink_to(real_other / "target.txt")
    with pytest.raises(ValueError):
        sgr.export_guest_artifacts(["/workspace/symleaf.txt"], export_root, transfer_fn=lambda gp: b"x")

    # 6. Enforces 4 MiB per-file, 32 MiB aggregate, and 32-file count caps.
    with pytest.raises(ValueError, match="exceeds maximum"):
        sgr.export_guest_artifacts(
            ["/workspace/too-big.bin"],
            tmp_path / "exp-big",
            transfer_fn=lambda gp: b"b" * (sgr.MAX_FILE_BYTES + 1),
        )

    with pytest.raises(ValueError, match="Total exported artifact size"):
        sgr.export_guest_artifacts(
            [f"/workspace/part_{i}.bin" for i in range(9)],
            tmp_path / "exp-total",
            transfer_fn=lambda gp: b"c" * sgr.MAX_FILE_BYTES,
        )

    with pytest.raises(ValueError, match="between 1 and 32"):
        sgr.export_guest_artifacts(
            [f"/workspace/f_{i}.txt" for i in range(33)],
            tmp_path / "exp-count",
            transfer_fn=lambda gp: b"x",
        )


# ---------------------------------------------------------------------------
# 6. Real AppService E2E: verification.surfaces & verification.fast on sandbox_vm
# ---------------------------------------------------------------------------


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_app_service_sandbox_vm_staging_verify_export_pinning_and_revocation(tmp_path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "index.html").write_text("<html><body><button id='inc'>+1</button><span>Count: 0</span></body></html>")
    (ws / "app.js").write_text("document.querySelector('#inc').onclick = () => {};")
    (ws / ".env").write_text("OPENAI_API_KEY=sk-never-stage-me")

    guest_fs: dict[str, bytes] = {
        "/workspace/reports/result.json": b'{"verified":true,"clicks":1}',
    }

    def fake_transfer(direction: str, guest_path: str, source: Path | None) -> Any:
        if direction == "upload":
            assert source is not None
            guest_fs[guest_path] = source.read_bytes()
            return {
                "guest_path": guest_path,
                "bytes": len(guest_fs[guest_path]),
                "sha256": hashlib.sha256(guest_fs[guest_path]).hexdigest(),
            }
        if direction == "export":
            return guest_fs[guest_path]
        raise AssertionError(f"Unexpected direction: {direction}")

    srv = _UnixReachServer(token="e2e-guest-token-777", page_text_after_click="Count: 1")
    app = AppService(tmp_path / "app", workspace=ws)
    try:
        if app.smart_tools is None:
            app.smart_tools = SmartToolsManager(app)
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]

        bridge = sgr.GuestReachBridge(
            device_id="sandbox-vm-e2e-1",
            socket_path=srv.socket_path,
            token="e2e-guest-token-777",
            instance_id="inst-e2e-1",
            owner="unified-e2e",
            browser_ready=False,
            vm_isolated=True,
            disposable=True,
            network_policy="internet-only",
            transfer_fn=fake_transfer,
        )
        app.computers.register_guest_bridge(bridge)

        # Before probe_readiness, socketReady=True but observed browserReady=False.
        pre_probe = await app.app_bridge("dispatch", {"action": "verification.surfaces", "args": {}}, sid)
        assert pre_probe["result"]["surfaces"]["sandbox_vm"]["socketReady"] is True
        assert pre_probe["result"]["surfaces"]["sandbox_vm"]["browserReady"] is False

        # Probe guest readiness -> browserReady becomes True.
        await app.computers.probe_readiness("sandbox-vm-e2e-1")

        # 1. verification.surfaces sees sandbox_vm ready while computers.list hides the disposable VM.
        surfaces_res = await app.app_bridge("dispatch", {"action": "verification.surfaces", "args": {}}, sid)
        sb_surface = surfaces_res["result"]["surfaces"]["sandbox_vm"]
        assert sb_surface["available"] is True
        assert sb_surface["status"] == "ready"
        assert sb_surface["socketReady"] is True
        assert sb_surface["browserReady"] is True
        assert sb_surface["vmIsolated"] is True
        assert sb_surface["deviceId"] == "sandbox-vm-e2e-1"

        computers_res = await app.dispatch("computers.list", {"sessionId": sid}, include_state=False)
        assert computers_res["result"]["devices"] == []

        # 2. Full E2E verification.fast with surface="sandbox_vm", stageFiles, entryFile, exportArtifacts.
        fast_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "stageFiles": ["index.html", "app.js"],
                    "entryFile": "index.html",
                    "exportArtifacts": ["/workspace/reports/result.json"],
                    "interactions": [
                        {"name": "click_inc", "action": "click", "selector": "#inc", "expectText": "Count: 1"}
                    ],
                    "timeoutSeconds": 15,
                },
            },
            sid,
        )
        result = fast_res["result"]
        assert result["state"] == "verified_fast"
        assert result["surface"] == "sandbox_vm"
        assert result["stagedFiles"]["guestRoot"].startswith("/workspace/stage-")
        assert [f["relativePath"] for f in result["stagedFiles"]["files"]] == ["index.html", "app.js"]
        assert len(result["exportedArtifacts"]["files"]) == 1
        exported_path = Path(result["exportedArtifacts"]["files"][0]["hostPath"])
        assert exported_path.read_bytes() == b'{"verified":true,"clicks":1}'
        assert stat.S_IMODE(exported_path.lstat().st_mode) == 0o600
        # Verify browser.open received the guest file:///workspace/<stage_id>/index.html URL.
        open_reqs = [r for r in srv.requests if r["body"].get("method") == "browser.open"]
        assert open_reqs[-1]["body"]["params"]["url"] == f"file://{result['stagedFiles']['guestRoot']}/index.html"

        # 3. Raw host file:// URL targeting sandbox_vm fails closed with not_checked (zero browser.open).
        calls_before = len(srv.requests)
        host_file_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "url": f"file://{ws / 'index.html'}",
                    "interactions": [{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
                },
            },
            sid,
        )
        assert host_file_res["result"]["state"] == "not_checked"
        assert "Host file:// URLs" in host_file_res["result"]["reason"]
        assert len(srv.requests) == calls_before

        # Encoded traversal under file:///workspace/ also fails closed.
        trav_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "url": "file:///workspace/%2e%2e/etc/passwd",
                    "interactions": [{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
                },
            },
            sid,
        )
        assert trav_res["result"]["state"] == "not_checked"
        assert len(srv.requests) == calls_before

        # 4. Secret file (.env) in stageFiles is rejected with 400 AppError (zero uploads/browser calls).
        with pytest.raises(AppError) as exc_sec:
            await app.app_bridge(
                "dispatch",
                {
                    "action": "verification.fast",
                    "args": {
                        "surface": "sandbox_vm",
                        "stageFiles": [".env"],
                        "entryFile": ".env",
                    },
                },
                sid,
            )
        assert exc_sec.value.status == 400
        assert len(srv.requests) == calls_before

        # 5. Surface pinning: if separate_browser comes online MID-RUN, pinned sandbox_vm stays pinned!
        clicks_seen = {"n": 0}

        def bring_separate_browser_online_on_first_click(method: str, params: dict[str, Any]):
            if method == "browser.action" and params.get("action") == "click":
                clicks_seen["n"] += 1
                if clicks_seen["n"] == 1:
                    app.smart_tools.state["servers"].append({
                        "id": "sep-browser-late",
                        "name": "Late Separate Browser",
                        "integration": "amplifier-reach",
                        "reachLocal": True,
                        "connectionState": "ready",
                        "tools": [],
                    })
                    app.computers.readiness["sep-browser-late"] = {
                        "ready": True,
                        "device": {"device_id": "dev-sep", "access_mode": "browser-only"},
                        "capabilities": {"access_mode": "browser-only", "browser": {"available": True}},
                        "issues": [],
                    }
            return None

        srv.on_call = bring_separate_browser_online_on_first_click
        pinned_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "url": "file:///workspace/stage-pinned/index.html",
                    "interactions": [
                        {"name": "step_1", "action": "click", "selector": "#inc", "expectText": "Count: 1"},
                        {"name": "step_2", "action": "click", "selector": "#inc", "expectText": "Count: 1"},
                    ],
                },
            },
            sid,
        )
        assert pinned_res["result"]["state"] == "verified_fast"
        assert pinned_res["result"]["surface"] == "sandbox_vm"
        assert clicks_seen["n"] == 2

        # 6. Mid-run interrupt between interaction 1 and 2 via real computers.interrupt(sid):
        #    control.stop hits the guest UDS server, step 2 NEVER executes, result is unknown.
        step2_seen = {"hit": False}
        loop = asyncio.get_running_loop()

        def interrupt_after_step1(method: str, params: dict[str, Any]):
            if method == "browser.action" and params.get("action") == "click":
                selector = (params.get("params") or {}).get("selector")
                if selector == "#first":
                    fut = asyncio.run_coroutine_threadsafe(app.computers.interrupt(sid), loop)
                    fut.result(timeout=5)
                elif selector == "#second":
                    step2_seen["hit"] = True
            return None

        srv.on_call = interrupt_after_step1
        interrupted_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "url": "file:///workspace/stage-pinned/index.html",
                    "interactions": [
                        {"name": "step_1", "action": "click", "selector": "#first", "expectText": "Count: 1"},
                        {"name": "step_2", "action": "click", "selector": "#second", "expectText": "Count: 1"},
                    ],
                },
            },
            sid,
        )
        assert interrupted_res["result"]["state"] == "unknown"
        assert step2_seen["hit"] is False
        assert any(r["body"].get("method") == "control.stop" for r in srv.requests)

        # 7. Mid-run revocation (unregister_guest_bridge between interaction 1 and 2):
        #    step 2 NEVER executes, result is unknown.
        step2_revoked = {"hit": False}

        def revoke_after_step1(method: str, params: dict[str, Any]):
            if method == "browser.action" and params.get("action") == "click":
                selector = (params.get("params") or {}).get("selector")
                if selector == "#first":
                    app.computers.unregister_guest_bridge("sandbox-vm-e2e-1")
                elif selector == "#second":
                    step2_revoked["hit"] = True
            return None

        srv.on_call = revoke_after_step1
        revoked_res = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "surface": "sandbox_vm",
                    "url": "file:///workspace/stage-pinned/index.html",
                    "interactions": [
                        {"name": "step_1", "action": "click", "selector": "#first", "expectText": "Count: 1"},
                        {"name": "step_2", "action": "click", "selector": "#second", "expectText": "Count: 1"},
                    ],
                },
            },
            sid,
        )
        assert revoked_res["result"]["state"] == "unknown"
        assert step2_revoked["hit"] is False
    finally:
        await app.close()
        srv.close()


@_POSIX_ONLY
def test_attach_sandbox_guest_reach_starts_bridge_and_wires_default_qga_transfer(monkeypatch, tmp_path):
    srv = _UnixReachServer(token="attached-start-token-999")
    events: list[str] = []

    class _FakeReachBridge:
        local_socket = srv.socket_path

        def start(self) -> Path:
            events.append("bridge.start")
            return self.local_socket

        def close(self) -> None:
            events.append("bridge.close")

    guest_files: dict[str, bytes] = {}

    def _fake_execute(instance_id, argv, timeout, input_data=None):
        assert instance_id == "vm-qga-1"
        assert argv[:4] == ["/usr/bin/python3", "-B", "-I", "-c"]
        assert isinstance(input_data, (bytes, bytearray))
        header_line, body = input_data.split(b"\n", 1)
        header = json.loads(header_line.decode("utf-8"))
        if header["direction"] == "upload":
            assert header.get("create_parents") is True
            assert header.get("mode") == 0o644
            guest_files[header["path"]] = body
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps({
                    "direction": "upload",
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
                    "scope": {
                        "root_device": 1,
                        "root_inode": 2,
                        "parent_device": 1,
                        "parent_inode": 3,
                        "resolution": "openat2",
                    },
                }),
                stderr="",
            )
        exported = guest_files[header["path"]]
        import base64 as _b64

        return SimpleNamespace(
            exit_code=0,
            stdout=json.dumps({
                "direction": "export",
                "bytes": len(exported),
                "sha256": hashlib.sha256(exported).hexdigest(),
                "data": _b64.b64encode(exported).decode("ascii"),
                "scope": {
                    "root_device": 1,
                    "root_inode": 2,
                    "parent_device": 1,
                    "parent_inode": 3,
                    "file_device": 1,
                    "file_inode": 4,
                    "resolution": "openat2",
                },
            }),
            stderr="",
        )

    fake_engine = SimpleNamespace(
        open_reach_bridge=lambda identity, connect_timeout=5.0: _FakeReachBridge(),
        execute=_fake_execute,
    )

    from sandbox_computer.engines import reach_bridge as sb_rb

    real_wait = sb_rb.wait_for_reach_health

    def _recording_wait(socket_path, **kw):
        events.append("wait_for_reach_health")
        assert "bridge.start" in events, "ReachBridge.start() must run before wait_for_reach_health()"
        return real_wait(socket_path, **kw)

    monkeypatch.setattr(sb_rb, "wait_for_reach_health", _recording_wait)
    monkeypatch.setattr(
        sb_rb,
        "read_guest_reach_connection",
        lambda engine, identity, **kw: {"token": "attached-start-token-999", "device_id": "guest-dev-qga"},
    )

    registered: dict[str, Any] = {}
    fake_computers = SimpleNamespace(
        register_guest_bridge=lambda b: registered.__setitem__(b.device_id, b) or b.device_id,
        unregister_guest_bridge=lambda did, expected=None: registered.pop(did, None),
    )

    src = tmp_path / "demo.txt"
    src.write_bytes(b"hello-from-host")
    try:
        with sgr.attach_sandbox_guest_reach(
            fake_computers,
            engine=fake_engine,
            instance_id="vm-qga-1",
            owner="owner-qga",
            spec=SimpleNamespace(accelerator="tcg"),
            health_timeout=5.0,
        ) as attachment:
            assert events[:2] == ["bridge.start", "wait_for_reach_health"]
            # Software emulation (tcg) MUST NEVER be marked vm_isolated=True!
            assert attachment.bridge.vm_isolated is False
            assert attachment.bridge.browser_ready is True
            upload_fn = attachment.bridge.upload_transfer_fn()
            export_fn = attachment.bridge.export_transfer_fn()
            assert upload_fn is not None and export_fn is not None

            up_receipt = upload_fn(src, "/workspace/stage-1/demo.txt")
            assert up_receipt["bytes"] == len(b"hello-from-host")
            assert up_receipt["sha256"] == hashlib.sha256(b"hello-from-host").hexdigest()

            exp_receipt = export_fn("/workspace/stage-1/demo.txt")
            assert exp_receipt["data"] == b"hello-from-host"
            assert exp_receipt["sha256"] == up_receipt["sha256"]
        assert "bridge.close" in events
    finally:
        srv.close()


@_POSIX_ONLY
def test_make_engine_qga_transfer_fn_rejects_bad_inputs_and_corrupted_responses(tmp_path):
    good = tmp_path / "good.txt"
    good.write_bytes(b"payload")
    good_sha = hashlib.sha256(b"payload").hexdigest()
    link = tmp_path / "link.txt"
    link.symlink_to(good)

    bad_exit_engine = SimpleNamespace(
        execute=lambda *a, **k: SimpleNamespace(exit_code=1, stdout="", stderr="permission denied")
    )
    fn_bad_exit = sgr.make_engine_qga_transfer_fn(bad_exit_engine, "vm-1")
    with pytest.raises(ValueError, match="Unsupported transfer direction"):
        fn_bad_exit("delete", "/workspace/a.txt", None)
    with pytest.raises(ValueError, match="must be a normalized file under /workspace/"):
        fn_bad_exit("export", "/etc/passwd", None)
    with pytest.raises(ValueError, match="could not be opened safely"):
        fn_bad_exit("upload", "/workspace/a.txt", link)
    with pytest.raises(ValueError, match="Guest QGA export failed"):
        fn_bad_exit("export", "/workspace/a.txt", None)

    corrupt_sha_engine = SimpleNamespace(
        execute=lambda *a, **k: SimpleNamespace(
            exit_code=0,
            stdout=json.dumps({
                "direction": "export",
                "bytes": 7,
                "sha256": "0" * 64,
                "data": "cGF5bG9hZA==",
                "scope": {
                    "root_device": 1,
                    "root_inode": 2,
                    "parent_device": 1,
                    "parent_inode": 3,
                    "file_device": 1,
                    "file_inode": 4,
                    "resolution": "openat2",
                },
            }),
            stderr="",
        )
    )
    fn_corrupt = sgr.make_engine_qga_transfer_fn(corrupt_sha_engine, "vm-1")
    with pytest.raises(ValueError, match="malformed-transfer-response|checksum"):
        fn_corrupt("export", "/workspace/a.txt", None)

    # Delegates to sandbox_computer.lib.guest_transfer_bytes with create_parents=True/mode=0o644 on upload
    # and create_parents=False/mode=0o600 on export, preserving exact return shapes.
    seen_headers: list[dict[str, object]] = []

    def _ok_execute(_identity, argv, _timeout, *, input_data=b""):
        assert argv[:4] == ["/usr/bin/python3", "-B", "-I", "-c"]
        raw_header, body = input_data.split(b"\n", 1)
        header = json.loads(raw_header)
        seen_headers.append(header)
        if header["direction"] == "upload":
            assert body == b"payload"
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps({
                    "direction": "upload",
                    "bytes": len(body),
                    "sha256": good_sha,
                    "scope": {
                        "root_device": 1,
                        "root_inode": 2,
                        "parent_device": 1,
                        "parent_inode": 3,
                        "resolution": "openat2",
                    },
                }),
                stderr="",
            )
        return SimpleNamespace(
            exit_code=0,
            stdout=json.dumps({
                "direction": "export",
                "bytes": 7,
                "sha256": good_sha,
                "data": "cGF5bG9hZA==",
                "scope": {
                    "root_device": 1,
                    "root_inode": 2,
                    "parent_device": 1,
                    "parent_inode": 3,
                    "file_device": 1,
                    "file_inode": 4,
                    "resolution": "openat2",
                },
            }),
            stderr="",
        )

    fn_ok = sgr.make_engine_qga_transfer_fn(SimpleNamespace(execute=_ok_execute), "vm-1", timeout=12.5)
    up = fn_ok("upload", "/workspace/stage-1/good.txt", good)
    assert up == {
        "direction": "upload",
        "guestPath": "/workspace/stage-1/good.txt",
        "bytes": 7,
        "sha256": good_sha,
    }
    ex = fn_ok("export", "/workspace/stage-1/good.txt", None)
    assert ex == {"data": b"payload", "sha256": good_sha}
    assert seen_headers[0]["create_parents"] is True
    assert seen_headers[0]["mode"] == 0o644
    assert "create_parents" not in seen_headers[1]
    assert "mode" not in seen_headers[1]


# ---------------------------------------------------------------------------
# 7. Portable cross-platform tests (run on Linux, macOS, AND Windows)
# ---------------------------------------------------------------------------


def test_portable_secret_denylist_path_validation_and_vm_isolation_derivation():
    for forbidden in (
        ".env",
        ".envrc",
        ".git-credentials",
        "keys.env",
        "prod.env",
        "config/app.local.env",
        ".env.production",
        ".ssh/id_ed25519",
        ".git/config",
        ".docker/config.json",
        "certs/private.key",
        "certs/server.pem",
        "nested/MySecretData/file.txt",
    ):
        with pytest.raises(ValueError, match="forbidden"):
            sgr.validate_relative_stage_path(forbidden)

    assert sgr.validate_relative_stage_path("dist/a#b.html") == "dist/a#b.html"
    assert sgr.validate_guest_export_path("/workspace/reports/out.json") == (
        "/workspace/reports/out.json",
        "reports/out.json",
    )
    assert sgr.is_guest_workspace_file_url("file:///workspace/stage-1/dir/a%23b.html") is True
    assert sgr.is_guest_workspace_file_url("file:///workspace/%2e%2e/etc/passwd") is False
    assert sgr.is_guest_workspace_file_url("file:///etc/hosts") is False

    # derive_vm_isolated: hardware accelerators -> True, tcg/unknown -> False, conflict -> ValueError.
    assert sgr.derive_vm_isolated(accelerator="hvf") is True
    assert sgr.derive_vm_isolated(accelerator="kvm") is True
    assert sgr.derive_vm_isolated(accelerator="whpx") is True
    assert sgr.derive_vm_isolated(spec=SimpleNamespace(accelerator="hvf")) is True
    assert sgr.derive_vm_isolated(spec={"accelerator": "kvm"}) is True
    assert sgr.derive_vm_isolated(accelerator="tcg") is False
    assert sgr.derive_vm_isolated(spec=SimpleNamespace(accelerator="tcg")) is False
    assert sgr.derive_vm_isolated() is False
    with pytest.raises(ValueError, match="hardware-virtualized"):
        sgr.derive_vm_isolated(accelerator="tcg", vm_isolated=True)


def test_portable_computers_duplicate_registration_refused_and_identity_scoped_unregister(tmp_path):
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        bridge_a = SimpleNamespace(device_id="sb-dup-1", validate_socket=lambda: Path("/fake.sock"))
        bridge_b = SimpleNamespace(device_id="sb-dup-1", validate_socket=lambda: Path("/fake2.sock"))

        assert app.computers.register_guest_bridge(bridge_a) == "sb-dup-1"
        with pytest.raises(ValueError, match="already registered"):
            app.computers.register_guest_bridge(bridge_b)

        # Identity-scoped unregister with wrong expected object MUST NOT remove bridge_a.
        assert app.computers.unregister_guest_bridge("sb-dup-1", expected=bridge_b) is False
        assert app.computers.guest_bridge("sb-dup-1") is bridge_a

        # Identity-scoped unregister with matching expected object removes bridge_a.
        assert app.computers.unregister_guest_bridge("sb-dup-1", expected=bridge_a) is True
        assert app.computers.guest_bridge("sb-dup-1") is None
        assert app.computers.unregister_guest_bridge("sb-dup-1", expected=bridge_a) is False
    finally:
        asyncio.run(app.close())


def test_portable_staging_toctou_hash_mismatch_and_export_bounds(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "index.html").write_bytes(b"<html>v1</html>")
    plan = sgr.plan_workspace_staging(ws, ["index.html"], stage_id="stage-toctou")
    item = plan.files[0]

    # 1. Uploader returning mismatched SHA-256 fails closed.
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        sgr.stage_single_workspace_file(
            item,
            workspace_root=plan.workspace_root,
            transfer_fn=lambda src, dst: {"bytes": item.size_bytes, "sha256": "0" * 64},
        )

    # 2. Concurrent in-place edit during uploader returning None fails closed on post-read check.
    def _mutating_uploader(src: Path, _dst: str) -> None:
        src.write_bytes(b"<html>v2</html>")

    with pytest.raises(ValueError, match="changed during upload"):
        sgr.stage_single_workspace_file(
            item,
            workspace_root=plan.workspace_root,
            transfer_fn=_mutating_uploader,
        )

    # 3. Portable export bounds & overwrite refusal (no POSIX-only permissions assertions).
    export_root = tmp_path / "exports"
    data = b"portable-artifact-bytes"
    res = sgr.export_guest_artifacts(
        ["/workspace/out/report.txt"],
        export_root,
        transfer_fn=lambda _gp: {"data": data, "sha256": hashlib.sha256(data).hexdigest()},
    )
    assert Path(res["files"][0]["hostPath"]).read_bytes() == data
    with pytest.raises(ValueError, match="Refusing to overwrite"):
        sgr.export_guest_artifacts(["/workspace/out/report.txt"], export_root, transfer_fn=lambda _gp: b"x")


@pytest.mark.asyncio
async def test_portable_sandbox_vm_ee5_host_local_and_offline_urls_return_not_checked(tmp_path):
    browser_calls: list[tuple[str, dict[str, Any]]] = []

    def _make_fake_app(network_policy: str):
        bridge = SimpleNamespace(
            device_id="sb-url-1",
            instance_id="inst-url-1",
            access_mode="browser-only",
            browser_ready=True,
            vm_isolated=True,
            session_id=None,
            disposable=True,
            network_policy=network_policy,
            socket_ready=lambda: True,
        )

        async def _fake_call(device_id, method, params=None, **_kw):
            browser_calls.append((method, dict(params or {})))
            if method == "browser.open":
                return {"structuredContent": {"request_id": "r1", "result": {"status": "completed", "target": {"id": "p1", "url": params["url"]}}}}
            if method == "browser.observe":
                return {"structuredContent": {"request_id": "r2", "result": {"status": "completed", "target": {"id": "p1"}, "title": "OK", "text": "OK"}}}
            if method == "browser.action" and (params or {}).get("action") == "console":
                return {"structuredContent": {"request_id": "r3", "result": {"status": "completed", "pageerror_captured": True, "errors_dropped": 0, "entries": []}}}
            if method == "browser.action":
                return {"structuredContent": {"request_id": "r4", "result": {"status": "completed", "target": {"id": "p1"}, "result": []}}}
            return {"structuredContent": {"request_id": "r5", "result": {"status": "completed"}}}

        return SimpleNamespace(
            data_dir=tmp_path,
            computers=SimpleNamespace(
                guest_bridges=lambda: (bridge,),
                guest_bridge=lambda did: bridge if did == "sb-url-1" else None,
                rows=lambda: [],
                project=lambda _sid=None: {"devices": []},
                call=_fake_call,
            ),
        )

    # 1. internet-only VM refuses localhost, *.localhost, RFC1918, link-local, RFC6598, 0.0.0.0/8, IPv6 private/loopback/mapped/NAT64.
    inet_app = _make_fake_app("internet-only")
    for blocked_url in (
        "http://localhost:8000/",
        "https://app.localhost:3000/",
        "http://127.0.0.1:8080/",
        "http://10.1.2.3/",
        "http://172.16.5.4/",
        "http://192.168.1.50/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://0.0.0.0:8000/",
        "http://[::1]:8000/",
        "http://[::]:8000/",
        "http://[fc00::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:100.64.0.1]/",
        "http://[64:ff9b::127.0.0.1]/",
    ):
        res = await dv.verify_web_deliverable_fast(inet_app, url=blocked_url, surface="sandbox_vm")
        assert res["state"] == "not_checked", f"{blocked_url} should be not_checked, got {res}"
        assert res["surface"] == "sandbox_vm"
        assert "unreachable" in res["reason"].lower()
    assert browser_calls == []

    # 2. Offline (network_policy="none") VM refuses public http(s) URLs with not_checked (zero browser calls).
    offline_app = _make_fake_app("none")
    offline_res = await dv.verify_web_deliverable_fast(offline_app, url="https://example.com/", surface="sandbox_vm")
    assert offline_res["state"] == "not_checked"
    assert offline_res["surface"] == "sandbox_vm"
    assert "offline" in offline_res["reason"].lower()
    assert browser_calls == []

    # 3. Public HTTPS on internet-only VM IS allowed to invoke guest Chromium.
    pub_res = await dv.verify_web_deliverable_fast(inet_app, url="https://example.com/", surface="sandbox_vm")
    assert pub_res["state"] == "not_checked"  # no interactions supplied, but browser DID open!
    assert any(method == "browser.open" and params.get("url") == "https://example.com/" for method, params in browser_calls)


@pytest.mark.asyncio
async def test_portable_entry_file_percent_encoding_and_per_file_cancellation_partial_receipts(tmp_path):
    ws = tmp_path / "ws"
    (ws / "dir").mkdir(parents=True)
    (ws / "dir" / "a#b.html").write_text("<html><body>Count: 1</body></html>", encoding="utf-8")
    (ws / "dir" / "second.js").write_text("console.log(2);", encoding="utf-8")
    (ws / "dir" / "third.js").write_text("console.log(3);", encoding="utf-8")

    opened_urls: list[str] = []
    uploaded_paths: list[str] = []
    exported_paths: list[str] = []
    active_bridges: list[Any] = []

    def _upload_fn(src: Path, guest_path: str) -> dict[str, Any]:
        data = src.read_bytes()
        uploaded_paths.append(guest_path)
        return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    def _export_fn(guest_path: str) -> dict[str, Any]:
        exported_paths.append(guest_path)
        data = f"content:{guest_path}".encode("utf-8")
        return {"data": data, "sha256": hashlib.sha256(data).hexdigest()}

    bridge = SimpleNamespace(
        device_id="sb-encode-1",
        instance_id="inst-encode-1",
        access_mode="browser-only",
        browser_ready=True,
        vm_isolated=True,
        session_id="sess-1",
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
        upload_transfer_fn=lambda: _upload_fn,
        export_transfer_fn=lambda: _export_fn,
    )
    active_bridges.append(bridge)

    async def _fake_call(_device_id, method, params=None, **_kw):
        params = params or {}
        if method == "browser.open":
            opened_urls.append(params["url"])
            return {"structuredContent": {"request_id": "r1", "result": {"status": "completed", "target": {"id": "p1", "url": params["url"]}}}}
        if method == "browser.observe":
            return {"structuredContent": {"request_id": "r2", "result": {"status": "completed", "target": {"id": "p1"}, "title": "OK", "text": "Count: 1"}}}
        if method == "browser.action" and params.get("action") == "console":
            return {"structuredContent": {"request_id": "r3", "result": {"status": "completed", "pageerror_captured": True, "errors_dropped": 0, "entries": []}}}
        if method == "browser.action":
            return {"structuredContent": {"request_id": "r4", "result": {"status": "completed", "target": {"id": "p1"}, "result": []}}}
        return {"structuredContent": {"request_id": "r5", "result": {"status": "completed"}}}

    fake_app = SimpleNamespace(
        data_dir=tmp_path,
        default_workspace=ws,
        computers=SimpleNamespace(
            guest_bridges=lambda: tuple(active_bridges),
            guest_bridge=lambda did: active_bridges[0] if active_bridges and active_bridges[0].device_id == did else None,
            rows=lambda: [],
            project=lambda _sid=None: {"devices": []},
            call=_fake_call,
        ),
    )

    # 1. Staged entryFile containing '#' is percent-encoded in the file:///workspace/... URL.
    ok_res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id="sess-1",
        surface="sandbox_vm",
        stage_files=["dir/a#b.html"],
        entry_file="dir/a#b.html",
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        workspace_root=ws,
    )
    assert ok_res["state"] == "verified_fast"
    assert opened_urls[-1].endswith("/dir/a%23b.html")

    # 2. Revocation between staged file 1 and file 2 stops before file 2 and returns truthful partial receipt.
    uploaded_paths.clear()

    def _revoke_after_first_upload(src: Path, guest_path: str) -> dict[str, Any]:
        receipt = _upload_fn(src, guest_path)
        active_bridges.clear()
        return receipt

    bridge.upload_transfer_fn = lambda: _revoke_after_first_upload
    partial_stage_res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id="sess-1",
        surface="sandbox_vm",
        stage_files=["dir/a#b.html", "dir/second.js", "dir/third.js"],
        entry_file="dir/a#b.html",
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        workspace_root=ws,
    )
    assert partial_stage_res["state"] == "unknown"
    assert len(uploaded_paths) == 1
    assert partial_stage_res["stagedFiles"]["partial"] is True
    assert [f["relativePath"] for f in partial_stage_res["stagedFiles"]["files"]] == ["dir/a#b.html"]

    # 3. Revocation between exported artifact 1 and artifact 2 stops before artifact 2 and returns partial receipt.
    active_bridges.append(bridge)
    bridge.upload_transfer_fn = lambda: _upload_fn
    exported_paths.clear()

    def _revoke_after_first_export(guest_path: str) -> dict[str, Any]:
        res = _export_fn(guest_path)
        active_bridges.clear()
        return res

    bridge.export_transfer_fn = lambda: _revoke_after_first_export
    partial_export_res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id="sess-1",
        surface="sandbox_vm",
        url="file:///workspace/stage-x/index.html",
        export_artifacts=["/workspace/out/one.txt", "/workspace/out/two.txt"],
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        export_root=tmp_path / "partial-exports",
    )
    assert partial_export_res["state"] == "unknown"
    assert exported_paths == ["/workspace/out/one.txt"]
    assert partial_export_res["exportedArtifacts"]["partial"] is True
    assert [f["guestPath"] for f in partial_export_res["exportedArtifacts"]["files"]] == ["/workspace/out/one.txt"]


def test_portable_computers_environment_attachment_lifecycle_and_close_guest_bridges(tmp_path):
    """Portable check: environment attachment tracking, superseding, detach, and idempotent close_guest_bridges."""
    from amplifier_web.computers import Computers

    computers = Computers(SimpleNamespace(state={}, smart_tools=None, db=None))
    events: list[tuple[str, str]] = []

    def _make_bridge(device_id: str):
        return SimpleNamespace(
            device_id=device_id,
            close=lambda: events.append(("bridge_close", device_id)),
        )

    def _make_attachment(device_id: str):
        bridge = _make_bridge(device_id)
        computers.register_guest_bridge(bridge)
        return sgr.GuestReachAttachment(
            computers=computers,
            bridge=bridge,
            reach_bridge=SimpleNamespace(close=lambda: events.append(("reach_close", device_id))),
            health={"status": "ok"},
        )

    first = _make_attachment("sandbox-vm-env1-a")
    computers.attach_environment_guest_reach("env1", first)
    assert computers.environment_guest_attachment("env1") is first

    # Superseding env1 detaches the previous attachment cleanly without disturbing the new one.
    second = _make_attachment("sandbox-vm-env1-b")
    computers.attach_environment_guest_reach("env1", second)
    assert computers.environment_guest_attachment("env1") is second
    assert computers.guest_bridge("sandbox-vm-env1-a") is None
    assert computers.guest_bridge("sandbox-vm-env1-b") is second.bridge
    assert ("reach_close", "sandbox-vm-env1-a") in events

    # Detaching an unknown env returns False; detaching env1 cleans up and returns True.
    assert computers.detach_environment_guest_reach("missing-env") is False
    assert computers.detach_environment_guest_reach("env1") is True
    assert computers.environment_guest_attachment("env1") is None
    assert computers.guest_bridge("sandbox-vm-env1-b") is None
    assert ("reach_close", "sandbox-vm-env1-b") in events

    # close_guest_bridges detaches tracked environment attachments AND closes standalone bridges idempotently.
    tracked = _make_attachment("sandbox-vm-env2")
    computers.attach_environment_guest_reach("env2", tracked)
    standalone = _make_bridge("sandbox-vm-standalone")
    computers.register_guest_bridge(standalone)

    closed = computers.close_guest_bridges()
    assert closed == 2
    assert computers.environment_guest_attachment("env2") is None
    assert computers.guest_bridges() == ()
    assert ("reach_close", "sandbox-vm-env2") in events
    assert ("bridge_close", "sandbox-vm-standalone") in events
    assert computers.close_guest_bridges() == 0


def test_portable_prune_verification_exports_age_count_bytes_and_keep_names(tmp_path):
    """Portable check: prune_verification_exports enforces age/count/bytes oldest-first and keeps unrelated/active dirs."""
    # Missing base or regular-file base returns zero cleanly.
    assert sgr.prune_verification_exports(tmp_path / "does-not-exist") == {
        "removed": 0, "removedBytes": 0, "kept": 0, "keptBytes": 0,
    }
    regular_file = tmp_path / "not-a-dir"
    regular_file.write_text("hi", encoding="utf-8")
    assert sgr.prune_verification_exports(regular_file) == {
        "removed": 0, "removedBytes": 0, "kept": 0, "keptBytes": 0,
    }

    with pytest.raises(ValueError):
        sgr.prune_verification_exports(tmp_path, max_runs=-1)
    with pytest.raises(ValueError):
        sgr.prune_verification_exports(tmp_path, max_age_seconds=-1.0)
    with pytest.raises(ValueError):
        sgr.prune_verification_exports(tmp_path, max_total_bytes=-1)
    with pytest.raises(ValueError):
        sgr.prune_verification_exports(tmp_path, max_runs=True)

    base = tmp_path / "verification-exports"
    base.mkdir()
    unrelated_dir = base / "notes"
    unrelated_dir.mkdir()
    (unrelated_dir / "keep.txt").write_bytes(b"u" * 500)
    unrelated_file = base / "README.txt"
    unrelated_file.write_bytes(b"readme")

    now = 1_700_000_000.0

    def _mk_run(name: str, age_s: float, size: int) -> Path:
        run_dir = base / name
        sub = run_dir / "sub"
        sub.mkdir(parents=True)
        (sub / "artifact.bin").write_bytes(b"x" * size)
        ts = now - age_s
        os.utime(run_dir, (ts, ts))
        return run_dir

    r_expired = _mk_run("sess1-run-000000000001", age_s=7200, size=100)
    r_old = _mk_run("sess1-run-000000000002", age_s=300, size=200)
    r_mid = _mk_run("run-000000000003", age_s=200, size=300)
    r_new = _mk_run("sess2-run-000000000004", age_s=100, size=250)
    r_active = _mk_run("sess2-run-000000000005", age_s=5000, size=400)  # older than max_age, but in keep_names!

    # 1. Age + count + total bytes pruning while keeping active run and unrelated entries.
    summary = sgr.prune_verification_exports(
        base,
        max_runs=3,
        max_age_seconds=3600,
        max_total_bytes=700,
        keep_names={r_active.name},
        now=now,
    )
    # r_expired evicted by age (100B); remaining: r_active(400), r_old(200), r_mid(300), r_new(250) -> 4 > max_runs=3
    # -> r_old(200B) evicted by count; remaining bytes = 400+300+250 = 950 > 700 -> r_mid(300B) evicted by bytes;
    # kept: r_active(400) + r_new(250) = 650 <= 700.
    assert summary == {"removed": 3, "removedBytes": 600, "kept": 2, "keptBytes": 650}
    assert not r_expired.exists()
    assert not r_old.exists()
    assert not r_mid.exists()
    assert r_new.exists()
    assert r_active.exists()
    assert unrelated_dir.exists() and (unrelated_dir / "keep.txt").read_bytes() == b"u" * 500
    assert unrelated_file.exists()

    # 2. Even with max_runs=0 and max_total_bytes=0, keep_names is strictly preserved.
    summary2 = sgr.prune_verification_exports(
        base,
        max_runs=0,
        max_age_seconds=0,
        max_total_bytes=0,
        keep_names={r_active.name},
        now=now,
    )
    assert summary2 == {"removed": 1, "removedBytes": 250, "kept": 1, "keptBytes": 400}
    assert not r_new.exists()
    assert r_active.exists()


@_POSIX_ONLY
def test_prune_verification_exports_refuses_symlinks_without_following(tmp_path):
    """POSIX check: prune_verification_exports never follows symlinked export_base, child dirs, or nested links."""
    real_target = tmp_path / "real-target"
    real_target.mkdir()
    target_run = real_target / "run-aaaaaaaaaaaa"
    target_run.mkdir()
    (target_run / "data.txt").write_bytes(b"precious")

    # 1. Symlinked export_base is refused with zero side effects.
    base_link = tmp_path / "base-link"
    base_link.symlink_to(real_target, target_is_directory=True)
    res = sgr.prune_verification_exports(base_link, max_runs=0, max_age_seconds=0)
    assert res == {"removed": 0, "removedBytes": 0, "kept": 0, "keptBytes": 0}
    assert (target_run / "data.txt").read_bytes() == b"precious"

    # 2. Symlinked child matching run-dir pattern is skipped; external target untouched.
    base = tmp_path / "verification-exports"
    base.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"keep-me")
    child_link = base / "run-bbbbbbbbbbbb"
    child_link.symlink_to(outside, target_is_directory=True)

    # 3. Regular run dir containing symlinks to outside files/dirs unlinks only the symlinks, never outside targets.
    regular_run = base / "run-cccccccccccc"
    regular_run.mkdir()
    (regular_run / "ok.txt").write_bytes(b"hello")
    (regular_run / "link-file").symlink_to(outside / "secret.txt")
    (regular_run / "link-dir").symlink_to(outside, target_is_directory=True)

    res2 = sgr.prune_verification_exports(base, max_runs=0, max_age_seconds=0)
    assert res2 == {"removed": 1, "removedBytes": 5, "kept": 0, "keptBytes": 0}
    assert not regular_run.exists()
    assert child_link.is_symlink()
    assert (outside / "secret.txt").read_bytes() == b"keep-me"


@pytest.mark.asyncio
async def test_portable_app_service_close_detaches_guest_bridges_and_prunes_exports(tmp_path):
    """Portable check: AppService.close() detaches guest bridges and runs best-effort verification export pruning."""
    data_dir = tmp_path / "app-data"
    ws = tmp_path / "workspace"
    ws.mkdir()
    app = AppService(data_dir, workspace=ws)

    closed: list[str] = []
    tracked_bridge = SimpleNamespace(device_id="sandbox-vm-close-tracked", close=lambda: closed.append("tracked-bridge"))
    app.computers.register_guest_bridge(tracked_bridge)
    attachment = sgr.GuestReachAttachment(
        computers=app.computers,
        bridge=tracked_bridge,
        reach_bridge=SimpleNamespace(close=lambda: closed.append("tracked-reach")),
        health={"status": "ok"},
    )
    app.computers.attach_environment_guest_reach("env-close-1", attachment)

    standalone_bridge = SimpleNamespace(
        device_id="sandbox-vm-close-standalone",
        close=lambda: closed.append("standalone-bridge"),
    )
    app.computers.register_guest_bridge(standalone_bridge)

    exports_base = data_dir / "artifacts" / "verification-exports"
    old_run = exports_base / "sess-run-111122223333"
    old_run.mkdir(parents=True)
    (old_run / "old.txt").write_bytes(b"expired")
    ancient = 1_000_000_000.0
    os.utime(old_run, (ancient, ancient))
    unrelated = exports_base / "keep-notes"
    unrelated.mkdir()
    (unrelated / "note.txt").write_bytes(b"stay")

    await app.close()

    assert app.computers.guest_bridges() == ()
    assert app.computers.environment_guest_attachment("env-close-1") is None
    assert "tracked-reach" in closed
    assert "standalone-bridge" in closed
    assert not old_run.exists()
    assert (unrelated / "note.txt").read_bytes() == b"stay"


@pytest.mark.asyncio
async def test_portable_deliverable_verification_prunes_old_managed_exports_keeping_active_run(tmp_path):
    """Portable check: managed export path prunes expired runs before exporting while preserving active run."""
    data_dir = tmp_path / "data"
    exports_base = data_dir / "artifacts" / "verification-exports"
    expired_run = exports_base / "sess_1-run-abcdef012345"
    expired_run.mkdir(parents=True)
    (expired_run / "stale.txt").write_bytes(b"stale")
    os.utime(expired_run, (1_000_000_000.0, 1_000_000_000.0))

    async def _fake_call(_device_id, method, params=None, **_kwargs):
        params = params or {}
        if method == "browser.open":
            return {"structuredContent": {"request_id": "r1", "result": {"status": "completed", "target": {"id": "tab-1", "url": params["url"]}}}}
        if method == "browser.observe":
            return {"structuredContent": {"request_id": "r2", "result": {"status": "completed", "target": {"id": "tab-1"}, "title": "OK", "text": "Count: 1"}}}
        if method == "browser.action" and params.get("action") == "console":
            return {"structuredContent": {"request_id": "r3", "result": {"status": "completed", "pageerror_captured": True, "errors_dropped": 0, "entries": []}}}
        if method == "browser.action":
            return {"structuredContent": {"request_id": "r4", "result": {"status": "completed", "target": {"id": "tab-1"}, "result": []}}}
        return {"structuredContent": {"request_id": "r5", "result": {"status": "completed"}}}

    bridge = SimpleNamespace(
        device_id="sandbox-vm-prune",
        session_id="sess_1",
        browser_ready=True,
        vm_isolated=True,
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
        upload_transfer_fn=lambda: None,
        export_transfer_fn=lambda: (lambda guest_path: {"data": b"fresh-artifact"}),
    )
    computers = SimpleNamespace(
        rows=list,
        call=_fake_call,
        guest_bridge=lambda did: bridge if did == bridge.device_id else None,
        guest_bridges=lambda: (bridge,),
        project=lambda _sid=None: {"devices": []},
    )
    fake_app = SimpleNamespace(computers=computers, data_dir=data_dir)

    res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id="sess_1",
        surface="sandbox_vm",
        url="file:///workspace/stage-1/index.html",
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        export_artifacts=["/workspace/out/fresh.txt"],
    )
    assert res["state"] == "verified_fast"
    assert not expired_run.exists()
    exported_path = Path(res["exportedArtifacts"]["files"][0]["hostPath"])
    assert exported_path.is_file()
    assert exported_path.read_bytes() == b"fresh-artifact"


def test_portable_computers_close_guest_bridges_closing_fence_rejects_and_closes_late_registrations():
    """Portable check: close_guest_bridges fences shutdown so late register/attach fail closed and clean up."""
    from amplifier_web.computers import Computers

    computers = Computers(SimpleNamespace(state={}, smart_tools=None, db=None))
    assert computers.close_guest_bridges() == 0

    events: list[str] = []
    late_bridge = SimpleNamespace(
        device_id="sandbox-vm-late-bridge",
        close=lambda: events.append("late-bridge-closed"),
    )
    with pytest.raises(RuntimeError, match="closing"):
        computers.register_guest_bridge(late_bridge)
    assert events == ["late-bridge-closed"]
    assert computers.guest_bridges() == ()

    late_attachment_bridge = SimpleNamespace(device_id="sandbox-vm-late-att")
    late_attachment = sgr.GuestReachAttachment(
        computers=computers,
        bridge=late_attachment_bridge,
        reach_bridge=SimpleNamespace(close=lambda: events.append("late-attachment-reach-closed")),
        health={"status": "ok"},
    )
    with pytest.raises(RuntimeError, match="closing"):
        computers.attach_environment_guest_reach("env-late", late_attachment)
    assert "late-attachment-reach-closed" in events
    assert computers.environment_guest_attachment("env-late") is None
    assert computers.guest_bridges() == ()


def test_portable_active_verification_export_run_protects_concurrent_run_from_pruning(tmp_path):
    """Portable check: concurrent active_verification_export_run protects in-flight runs from eviction."""
    base = tmp_path / "verification-exports"
    base.mkdir()
    now = 1_700_000_000.0

    def _mk(name: str, age_s: float, size: int) -> Path:
        run_dir = base / name
        run_dir.mkdir(parents=True)
        (run_dir / "data.bin").write_bytes(b"a" * size)
        ts = now - age_s
        os.utime(run_dir, (ts, ts))
        return run_dir

    settled_old = _mk("sess-a-run-000000000001", age_s=10_000, size=50)
    inflight_other = _mk("sess-b-run-000000000002", age_s=9_000, size=60)
    caller_run = _mk("sess-c-run-000000000003", age_s=10, size=40)

    with sgr.active_verification_export_run(base, inflight_other.name):
        summary = sgr.prune_verification_exports(
            base,
            max_runs=1,
            max_age_seconds=0,
            max_total_bytes=1,
            keep_names={caller_run.name},
            now=now,
        )
        assert summary == {"removed": 1, "removedBytes": 50, "kept": 2, "keptBytes": 100}
        assert not settled_old.exists()
        assert inflight_other.exists()
        assert caller_run.exists()

    # Once the in-flight run exits its context, it is unregistered and becomes eligible for pruning.
    assert base.resolve() not in sgr._ACTIVE_EXPORT_RUNS
    summary_after = sgr.prune_verification_exports(
        base,
        max_runs=1,
        max_age_seconds=3600,
        max_total_bytes=1000,
        keep_names={caller_run.name},
        now=now,
    )
    assert summary_after == {"removed": 1, "removedBytes": 60, "kept": 1, "keptBytes": 40}
    assert not inflight_other.exists()
    assert caller_run.exists()


@pytest.mark.asyncio
async def test_portable_deliverable_verification_post_settlement_pruning_and_unicode_session_slug(
    tmp_path,
    monkeypatch,
):
    """Portable check: post-settlement pruning enforces max_runs/max_total_bytes and Unicode session IDs produce ASCII slugs."""
    data_dir = tmp_path / "data"
    exports_base = data_dir / "artifacts" / "verification-exports"
    exports_base.mkdir(parents=True)

    # Pre-seed two fresh runs of 100 bytes each; after the new 100-byte run settles (3 runs / 300B),
    # post-settlement pruning with max_runs=2 & max_total_bytes=150 must evict both older runs immediately.
    older_1 = exports_base / "prev-run-111111111111"
    older_1.mkdir()
    (older_1 / "f.bin").write_bytes(b"1" * 100)
    os.utime(older_1, (time.time() - 300, time.time() - 300))

    older_2 = exports_base / "prev-run-222222222222"
    older_2.mkdir()
    (older_2 / "f.bin").write_bytes(b"2" * 100)
    os.utime(older_2, (time.time() - 200, time.time() - 200))

    prune_observations: list[tuple[bool, dict[str, int]]] = []

    def _bounded_prune(base_arg, **kwargs):
        # Verify the newly exported run directory already exists on disk when post-settlement prune runs.
        keep = set(kwargs.get("keep_names") or ())
        new_run_present = any((Path(base_arg) / name).is_dir() for name in keep)
        res = sgr.prune_verification_exports(
            base_arg,
            max_runs=2,
            max_total_bytes=150,
            keep_names=keep,
        )
        prune_observations.append((new_run_present, res))
        return res

    monkeypatch.setattr(dv, "prune_verification_exports", _bounded_prune)

    async def _fake_call(_device_id, method, params=None, **_kwargs):
        params = params or {}
        if method == "browser.open":
            return {"structuredContent": {"request_id": "r1", "result": {"status": "completed", "target": {"id": "tab-1", "url": params["url"]}}}}
        if method == "browser.observe":
            return {"structuredContent": {"request_id": "r2", "result": {"status": "completed", "target": {"id": "tab-1"}, "title": "OK", "text": "Count: 1"}}}
        if method == "browser.action" and params.get("action") == "console":
            return {"structuredContent": {"request_id": "r3", "result": {"status": "completed", "pageerror_captured": True, "errors_dropped": 0, "entries": []}}}
        if method == "browser.action":
            return {"structuredContent": {"request_id": "r4", "result": {"status": "completed", "target": {"id": "tab-1"}, "result": []}}}
        return {"structuredContent": {"request_id": "r5", "result": {"status": "completed"}}}

    unicode_sid = "sess-café-🎉"
    bridge = SimpleNamespace(
        device_id="sandbox-vm-unicode-prune",
        session_id=unicode_sid,
        browser_ready=True,
        vm_isolated=True,
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
        upload_transfer_fn=lambda: None,
        export_transfer_fn=lambda: (lambda _guest_path: {"data": b"z" * 100}),
    )
    computers = SimpleNamespace(
        rows=list,
        call=_fake_call,
        guest_bridge=lambda did: bridge if did == bridge.device_id else None,
        guest_bridges=lambda: (bridge,),
        project=lambda _sid=None: {"devices": []},
    )
    fake_app = SimpleNamespace(computers=computers, data_dir=data_dir)

    res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id=unicode_sid,
        surface="sandbox_vm",
        url="file:///workspace/stage-1/index.html",
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        export_artifacts=["/workspace/out/new.bin"],
    )
    assert res["state"] == "verified_fast"
    assert len(prune_observations) == 1
    assert prune_observations[0][0] is True  # ran AFTER export wrote the new run directory
    assert prune_observations[0][1] == {"removed": 2, "removedBytes": 200, "kept": 1, "keptBytes": 100}
    assert not older_1.exists()
    assert not older_2.exists()

    export_root = Path(res["exportedArtifacts"]["exportRoot"])
    assert export_root.is_dir()
    assert export_root.name.isascii()
    assert sgr._EXPORT_RUN_DIR_RE.fullmatch(export_root.name) is not None

    # Confirm the ASCII slug created from the Unicode session ID is itself prunable later.
    cleanup = sgr.prune_verification_exports(exports_base, max_runs=0, max_age_seconds=0)
    assert cleanup == {"removed": 1, "removedBytes": 100, "kept": 0, "keptBytes": 0}
    assert not export_root.exists()


@pytest.mark.asyncio
async def test_portable_delayed_export_cancellation_protects_worker_and_prunes_on_settlement(
    tmp_path,
    monkeypatch,
):
    """Portable check: cancelling during a worker-thread export keeps the run protected until the worker settles,
    then triggers post-settlement pruning on final release (for both cancelled and failed exports)."""
    data_dir = tmp_path / "data"
    exports_base = data_dir / "artifacts" / "verification-exports"
    exports_base.mkdir(parents=True)

    # Pre-seed two expired runs: one evicted during the manual concurrent prune, and one preserved
    # during that manual check so we can prove automatic post-settlement cleanup prunes it after cancel.
    other_stale = exports_base / "prev-run-aaaaaaaaaaaa"
    other_stale.mkdir()
    (other_stale / "old.bin").write_bytes(b"o" * 40)
    os.utime(other_stale, (1_000_000_000.0, 1_000_000_000.0))

    stale_for_settlement = exports_base / "prev-run-bbbbbbbbbbbb"
    stale_for_settlement.mkdir()
    (stale_for_settlement / "stale.bin").write_bytes(b"s" * 50)
    os.utime(stale_for_settlement, (1_000_000_000.0, 1_000_000_000.0))

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    post_prune_done = threading.Event()
    post_prune_calls: list[dict[str, int]] = []

    def _observing_prune(base_arg, **kwargs):
        try:
            res = sgr.prune_verification_exports(base_arg, **kwargs)
            post_prune_calls.append(res)
            return res
        finally:
            post_prune_done.set()

    monkeypatch.setattr(dv, "prune_verification_exports", _observing_prune)

    async def _fake_call(_device_id, method, params=None, **_kwargs):
        params = params or {}
        if method == "browser.open":
            return {"structuredContent": {"request_id": "r1", "result": {"status": "completed", "target": {"id": "tab-1", "url": params["url"]}}}}
        if method == "browser.observe":
            return {"structuredContent": {"request_id": "r2", "result": {"status": "completed", "target": {"id": "tab-1"}, "title": "OK", "text": "Count: 1"}}}
        if method == "browser.action" and params.get("action") == "console":
            return {"structuredContent": {"request_id": "r3", "result": {"status": "completed", "pageerror_captured": True, "errors_dropped": 0, "entries": []}}}
        if method == "browser.action":
            return {"structuredContent": {"request_id": "r4", "result": {"status": "completed", "target": {"id": "tab-1"}, "result": []}}}
        return {"structuredContent": {"request_id": "r5", "result": {"status": "completed"}}}

    def _delayed_export(_guest_path: str):
        started.set()
        try:
            assert release.wait(timeout=5.0)
            return {"data": b"delayed-export-bytes"}
        finally:
            finished.set()

    bridge = SimpleNamespace(
        device_id="sandbox-vm-cancel-export",
        session_id="sess_cancel",
        browser_ready=True,
        vm_isolated=True,
        disposable=True,
        network_policy="none",
        socket_ready=lambda: True,
        upload_transfer_fn=lambda: None,
        export_transfer_fn=lambda: _delayed_export,
    )
    computers = SimpleNamespace(
        rows=list,
        call=_fake_call,
        guest_bridge=lambda did: bridge if did == bridge.device_id else None,
        guest_bridges=lambda: (bridge,),
        project=lambda _sid=None: {"devices": []},
    )
    fake_app = SimpleNamespace(computers=computers, data_dir=data_dir)

    task = asyncio.create_task(
        dv.verify_web_deliverable_fast(
            fake_app,
            session_id="sess_cancel",
            surface="sandbox_vm",
            url="file:///workspace/stage-1/index.html",
            interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
            export_artifacts=["/workspace/out/delayed.bin"],
        )
    )
    try:
        # 1. Wait until the worker thread is actively inside export_fn, then cancel the outer coroutine.
        deadline = time.monotonic() + 5.0
        while not started.is_set() and time.monotonic() < deadline:
            await asyncio.sleep(0.01)
        assert started.is_set(), "Worker thread never entered delayed export_fn."

        inflight_dirs = [
            p for p in exports_base.iterdir()
            if p.is_dir() and p.name.startswith("sess_cancel-run-")
        ]
        assert len(inflight_dirs) == 1
        inflight_dir = inflight_dirs[0]
        run_slug = inflight_dir.name

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # 2. Outer coroutine has exited, but worker is still blocked (release unset):
        #    refcount must stay 1, post-settlement prune must NOT have fired yet, and concurrent
        #    prune_verification_exports(..., max_runs=0) MUST NOT evict the in-flight run directory.
        assert not post_prune_done.is_set()
        assert sgr._ACTIVE_EXPORT_RUNS.get(exports_base.resolve(), {}).get(run_slug) == 1

        inflight_prune = sgr.prune_verification_exports(
            exports_base,
            max_runs=0,
            max_age_seconds=0,
            keep_names={stale_for_settlement.name},
        )
        assert inflight_prune["removed"] == 1
        assert not other_stale.exists()
        assert inflight_prune["kept"] == 2
        assert inflight_dir.is_dir()
        assert stale_for_settlement.is_dir()

        # 3. Release worker thread and wait for settlement + automatic post-settlement pruning.
        release.set()
        assert finished.wait(timeout=5.0)
        assert post_prune_done.wait(timeout=5.0)

        assert len(post_prune_calls) == 1
        assert not stale_for_settlement.exists()
        assert exports_base.resolve() not in sgr._ACTIVE_EXPORT_RUNS

        # Confirm the settled run directory is now unlocked and prunable.
        final_cleanup = sgr.prune_verification_exports(exports_base, max_runs=0, max_age_seconds=0)
        assert final_cleanup["removed"] == 1
        assert final_cleanup["kept"] == 0
        assert not inflight_dir.exists()
    finally:
        release.set()

    # 4. Failed export also triggers best-effort post-settlement pruning and releases _ACTIVE_EXPORT_RUNS.
    stale_after_fail = exports_base / "prev-run-cccccccccccc"
    stale_after_fail.mkdir()
    (stale_after_fail / "stale.bin").write_bytes(b"f" * 30)
    os.utime(stale_after_fail, (1_000_000_000.0, 1_000_000_000.0))

    post_prune_done.clear()
    post_prune_calls.clear()
    bridge.export_transfer_fn = lambda: (lambda _guest_path: (_ for _ in ()).throw(RuntimeError("guest export broke")))

    failed_res = await dv.verify_web_deliverable_fast(
        fake_app,
        session_id="sess_cancel",
        surface="sandbox_vm",
        url="file:///workspace/stage-1/index.html",
        interactions=[{"action": "click", "selector": "#inc", "expectText": "Count: 1"}],
        export_artifacts=["/workspace/out/broken.bin"],
    )
    assert failed_res["state"] == "unknown"
    assert "guest export broke" in failed_res["reason"]
    assert post_prune_done.is_set()
    assert len(post_prune_calls) == 1
    assert not stale_after_fail.exists()
    assert exports_base.resolve() not in sgr._ACTIVE_EXPORT_RUNS
