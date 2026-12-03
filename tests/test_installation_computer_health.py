"""Real pinned HTTP transport for the closed installed Mac continuation."""
import json
import os
import uuid

import pytest
from aiohttp import web

from amplifier_web import auth, deployment, installation_health as health, tls

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Mac installed POSIX continuation")


@pytest.fixture
async def host(tmp_path, monkeypatch):
    home = tmp_path / "owned-home"
    home.mkdir(mode=0o700)
    config = tls.setup_local_ca(home, deployment.load_server_config(home))
    expected = {"version": "1.2.3", "revision": "a" * 40}
    token = home / "config/auth/control-token"
    token.parent.mkdir(mode=0o700)
    token.write_text("s" * 64 + "\n")
    token.chmod(0o600)
    state = {"requests": [], "expected": expected, "home": home, "token": token,
             "requestId": str(uuid.uuid4()), "health": None, "failure": None,
             "savedState": "completed", "savedReady": True, "ready": True, "service": "running"}
    async def endpoint(request):
        state["requests"].append((request.path, request.headers.get("Authorization"), request.host))
        if request.path == "/api/health":
            if state["failure"] == "redirect":
                raise web.HTTPFound("https://untrusted.invalid/api/health")
            if not request.headers.get("Authorization"):
                return web.json_response({"ok": True, "app": "amplifier-unified"})
            assert request.headers["Authorization"] == "Bearer " + "s" * 64
            return web.json_response(state["health"] or {"ok": True, "app": "amplifier-unified",
                "dataIdentity": auth.data_identity(home), **expected})
        payload = await request.json()
        state["payload"] = payload
        if state["failure"] == "lost":
            request.transport.abort()
            return web.Response()
        if state["failure"] == "missing":
            raise web.HTTPNotFound(text="private internal diagnostic")
        if state["failure"] == "oversize":
            return web.Response(body=b"x" * 131073)
        if state["failure"] == "malformed":
            return web.json_response({"accepted": True, "result": []})
        original = {"ready": state["savedReady"], "request": {
            "id": state.get("returnedId", state["requestId"]), "state": state["savedState"]}}
        result = original if payload["action"] == "computers.connect" else {
            "connectionRequest": original, "connectionObservation": {"ready": state["ready"]}}
        return web.json_response({"accepted": True, "effects": [], "result": result})
    app = web.Application()
    app.router.add_get("/api/health", endpoint)
    app.router.add_post("/api/actions", endpoint)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, ssl_context=tls.ssl_context(home, config)).start()
    port = runner.addresses[0][1]
    state["origin"] = f"https://localhost:{port}"
    deployment.save_server_config(home, {**config, "bind": ["127.0.0.1"], "port": port,
                                        "public_origins": [state["origin"]]})
    monkeypatch.setattr(health.sys, "platform", "darwin")
    monkeypatch.setattr(health, "service_state", lambda root: state["service"])
    try:
        yield state
    finally:
        await runner.cleanup()


async def call(host, mode="connect", revalidate=lambda: None):
    return await health.local_computer(host["home"], expected=host["expected"], origin=host["origin"],
        request_id=host["requestId"], mode=mode, revalidate=revalidate)


async def test_exact_leaf_precedes_existing_token_then_authenticated_single_connect(host, monkeypatch):
    original = health._computer_token
    def token(home):
        assert host["requests"] == [("/api/health", None, host["origin"].removeprefix("https://"))]
        return original(home)
    monkeypatch.setattr(health, "_computer_token", token)
    result = await call(host)
    assert result == {"status": "completed", "ready": True, "message": "This Mac is connected."}
    assert host["payload"] == {"action": "computers.connect", "args": {}, "id": host["requestId"]}
    assert [row[0] for row in host["requests"]] == ["/api/health", "/api/health", "/api/actions"]
    assert host["requests"][0][1] is None
    assert all(row[1] == "Bearer " + "s" * 64 for row in host["requests"][1:])
    assert "s" * 64 not in json.dumps(result)


@pytest.mark.parametrize("state,ready", [("completed", False), ("unknown", True), ("running", False)])
async def test_observe_uses_original_receipt_but_current_readiness_and_never_connects(host, state, ready):
    host.update(savedState=state, savedReady=not ready, ready=ready)
    result = await call(host, "observe")
    assert (result["status"], result["ready"]) == (state, ready)
    assert host["payload"] == {"action": "computers.status", "args": {"requestId": host["requestId"]}}


@pytest.mark.parametrize("failure", ["lost", "missing", "oversize", "malformed", "wrong-id"])
@pytest.mark.parametrize("mode", ["connect", "observe"])
async def test_unknown_reply_never_repeats_or_falls_back_to_connect(host, failure, mode):
    host["failure"] = failure
    if failure == "wrong-id":
        host["returnedId"] = str(uuid.uuid4())
    result = await call(host, mode)
    assert result["status"] == "unknown" and result["ready"] is False
    assert sum(row[0] == "/api/actions" for row in host["requests"]) == 1
    assert host["payload"]["action"] == ("computers.connect" if mode == "connect" else "computers.status")
    assert "private internal" not in result["message"]


@pytest.mark.parametrize("failure", ["stopped", "redirect", "pin", "untrusted-origin", "health", "version"])
async def test_unverified_or_stopped_host_never_gets_action(host, monkeypatch, failure):
    if failure == "stopped":
        host["service"] = "stopped"
    elif failure == "redirect":
        host["failure"] = "redirect"
    elif failure == "untrusted-origin":
        host["origin"] = "https://foreign.invalid"
    elif failure == "pin":
        from amplifier_web import update_readiness
        import aiohttp
        original = update_readiness.probe_targets
        monkeypatch.setattr(update_readiness, "probe_targets", lambda manager: (original(manager)[0], aiohttp.Fingerprint(b"x" * 32)))
    else:
        host["health"] = {"ok": True, "app": "amplifier-unified", **host["expected"],
                          "dataIdentity": auth.data_identity(host["home"])}
        if failure == "health":
            host["health"].pop("dataIdentity")
        else:
            host["health"]["version"] = "foreign"
    if failure in {"stopped", "redirect", "pin", "untrusted-origin"}:
        monkeypatch.setattr(health, "_computer_token", lambda *a: pytest.fail("No token read before exact peer"))
    result = await call(host)
    assert result["status"] == "unavailable" and not result["ready"]
    assert not any(row[0] == "/api/actions" for row in host["requests"])


@pytest.mark.parametrize("after_send", [False, True])
async def test_changed_installation_witness_before_or_after_post_preserves_uncertainty(host, after_send):
    calls = []
    def revalidate():
        calls.append(True)
        if (after_send and "payload" in host) or (not after_send and len(calls) == 2):
            raise ValueError("changed installation with private detail")
    result = await call(host, revalidate=revalidate)
    assert result["status"] == ("unknown" if after_send else "unavailable")
    assert ("payload" in host) is after_send
    assert "private detail" not in result["message"]


@pytest.mark.parametrize("change", ["missing", "symlink", "hardlink", "mode", "parent-mode", "malformed"])
async def test_existing_only_private_token_is_never_created_or_repaired(host, change):
    path = host["token"]
    if change == "missing":
        path.unlink()
    elif change == "symlink":
        path.rename(path.with_name("other"))
        path.symlink_to(path.with_name("other"))
    elif change == "hardlink":
        os.link(path, path.with_name("other"))
    elif change == "mode":
        path.chmod(0o644)
    elif change == "parent-mode":
        path.parent.chmod(0o755)
    else:
        path.write_text("bad\n")
    before = path.lstat() if path.exists() else None
    result = await call(host)
    assert result["status"] == "unavailable" and "payload" not in host
    if before is None:
        assert not path.exists()
    else:
        after = path.lstat()
        assert (after.st_ino, after.st_mode, after.st_mtime_ns) == (before.st_ino, before.st_mode, before.st_mtime_ns)
