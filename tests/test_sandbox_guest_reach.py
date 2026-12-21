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
import tempfile
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from amplifier_web import execution_placement as placement
from amplifier_web import sandbox_guest_reach as sgr
from amplifier_web.errors import AppError
from amplifier_web.service import AppService
from amplifier_web.smart_tools import SmartToolsManager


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

        # probe_readiness clamps access_mode to browser-only even if guest reports full-computer.
        readiness = await bridge.probe_readiness()
        assert readiness["ready"] is True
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
    fake_computers = SimpleNamespace(
        register_guest_bridge=lambda b: registered.__setitem__(b.device_id, b) or b.device_id,
        unregister_guest_bridge=lambda did: registered.pop(did, None),
    )

    try:
        with sgr.attach_sandbox_guest_reach(
            fake_computers,
            engine=fake_engine,
            instance_id="vm-42",
            owner="owner-1",
            target_port=7331,
            health_timeout=5.0,
        ) as attachment:
            assert attachment.device_id == "sandbox-vm-vm-42"
            assert attachment.health["version"] == "0.6.10"
            assert "sandbox-vm-vm-42" in registered
        assert "sandbox-vm-vm-42" not in registered
        assert closed["count"] == 1
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 2. Computers registration: invisible in picker (EE1), callable & interruptible
# ---------------------------------------------------------------------------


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


def test_execution_placement_verify_web_prefers_separate_then_sandbox_then_personal(tmp_path):
    srv = _UnixReachServer(token="placement-tok")
    try:
        bridge = sgr.GuestReachBridge(
            device_id="sandbox-vm-place-1",
            socket_path=srv.socket_path,
            token="placement-tok",
            instance_id="inst-place-1",
            disposable=True,
            network_policy="internet-only",
        )

        # Both separate_browser AND sandbox_vm ready -> verify_web picks separate_browser; untrusted_file picks sandbox_vm.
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
        assert inv_both["surfaces"]["sandbox_vm"]["browserReady"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["vmIsolated"] is True
        assert inv_both["surfaces"]["sandbox_vm"]["deviceId"] == "sandbox-vm-place-1"
        assert placement.recommend_surface("verify_web", inv_both)["surface"] == "separate_browser"
        assert placement.recommend_surface("untrusted_file", inv_both)["surface"] == "sandbox_vm"
        assert srv.requests == []  # Passive read: ZERO network I/O!

        # Without separate_browser, verify_web prefers sandbox_vm over personal_computer.
        inv_no_sep = {
            "surfaces": {
                "separate_browser": {"available": False, "status": "unavailable"},
                "host_docker": {"available": False, "status": "unavailable"},
                "sandbox_vm": {
                    "available": True,
                    "status": "ready",
                    "browserReady": True,
                    "deviceId": "sandbox-vm-place-1",
                    "vmIsolated": True,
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

    # 3. Supports sandbox_computer.lib.transfer-style provenance dict with SHA-256 verification.
    staged_artifact = tmp_path / "sb-staging-artifact"
    staged_artifact.write_bytes(payload)
    res_prov = sgr.export_guest_artifacts(
        ["/workspace/reports/from-prov.json"],
        export_root,
        transfer_fn=lambda gp: {"artifact": str(staged_artifact), "sha256": expected_sha, "bytes": len(payload)},
    )
    assert Path(res_prov["files"][0]["hostPath"]).read_bytes() == payload

    # Detects SHA-256 mismatch in provenance dict and writes nothing.
    with pytest.raises(ValueError, match="SHA-256 verification"):
        sgr.export_guest_artifacts(
            ["/workspace/reports/corrupt.json"],
            export_root,
            transfer_fn=lambda gp: {"artifact": str(staged_artifact), "sha256": "0" * 64, "bytes": len(payload)},
        )
    assert not (export_root / "reports" / "corrupt.json").exists()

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
            return {"guest_path": guest_path, "bytes": len(guest_fs[guest_path])}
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
            disposable=True,
            network_policy="internet-only",
            transfer_fn=fake_transfer,
        )
        app.computers.register_guest_bridge(bridge)

        # 1. verification.surfaces sees sandbox_vm ready while computers.list hides the disposable VM.
        surfaces_res = await app.app_bridge("dispatch", {"action": "verification.surfaces", "args": {}}, sid)
        sb_surface = surfaces_res["result"]["surfaces"]["sandbox_vm"]
        assert sb_surface["available"] is True
        assert sb_surface["status"] == "ready"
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
        assert argv[:3] == ["/usr/bin/python3", "-I", "-c"]
        assert isinstance(input_data, (bytes, bytearray))
        header_line, body = input_data.split(b"\n", 1)
        header = json.loads(header_line.decode("utf-8"))
        if header["direction"] == "upload":
            guest_files[header["path"]] = body
            return SimpleNamespace(
                exit_code=0,
                stdout=json.dumps({
                    "direction": "upload",
                    "bytes": len(body),
                    "sha256": hashlib.sha256(body).hexdigest(),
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
        unregister_guest_bridge=lambda did: registered.pop(did, None),
    )

    src = tmp_path / "demo.txt"
    src.write_bytes(b"hello-from-host")
    try:
        with sgr.attach_sandbox_guest_reach(
            fake_computers,
            engine=fake_engine,
            instance_id="vm-qga-1",
            owner="owner-qga",
            health_timeout=5.0,
        ) as attachment:
            assert events[:2] == ["bridge.start", "wait_for_reach_health"]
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


def test_make_engine_qga_transfer_fn_rejects_bad_inputs_and_corrupted_responses(tmp_path):
    good = tmp_path / "good.txt"
    good.write_bytes(b"payload")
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
            }),
            stderr="",
        )
    )
    fn_corrupt = sgr.make_engine_qga_transfer_fn(corrupt_sha_engine, "vm-1")
    with pytest.raises(ValueError, match="SHA-256 verification"):
        fn_corrupt("export", "/workspace/a.txt", None)
