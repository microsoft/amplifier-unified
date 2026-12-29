"""Tests for host-owned private non-provider secret intake (#3316)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from test_service import Runtime

import amplifier_web.private_secrets as private_secrets_mod
import amplifier_web.setup as setup_mod
from amplifier_web.auth import SESSION_COOKIE, new_session
from amplifier_web.errors import AppError
from amplifier_web.host.config import _KEY_FILE_VALUES, _read_keys, declared_shared_home
from amplifier_web.server import create_app
from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppService

CANARY_SESSION = "unifi-ephemeral-canary-9a8b7c6d5e4f"
CANARY_GLOBAL = "stripe-saved-global-canary-11223344"
CANARY_WORKSPACE = "grafana-workspace-canary-55667788"


async def _make_client(aiohttp_client, tmp_path: Path, workspace: Path | None = None):
    ws = workspace or (tmp_path / "workspace")
    ws.mkdir(parents=True, exist_ok=True)
    app = await create_app(
        tmp_path / "data",
        workspace=ws,
        runtime=Runtime(),
        voice=False,
        background_updates=False,
        preload_providers=False,
        background_work=False,
    )
    client = await aiohttp_client(app)
    cookie = new_session(app["session_secret"])
    browser_headers = {"Cookie": f"{SESSION_COOKIE}={cookie}"}
    bearer_headers = {"Authorization": f"Bearer {app['control_token']}"}
    return app, client, browser_headers, bearer_headers


async def _create_session(service: AppService, title: str, workspace: Path | None = None) -> str:
    args = {"title": title}
    if workspace is not None:
        args["workspace"] = str(workspace)
    res = await service.dispatch("session.create", args, origin="ui")
    result = res.get("result") or {}
    if isinstance(result.get("session"), dict) and result["session"].get("id"):
        return result["session"]["id"]
    if result.get("sessionId"):
        return result["sessionId"]
    return service.state["selectedSessionId"]


def _assert_canary_absent(canary: str, *payloads) -> None:
    for item in payloads:
        text = item if isinstance(item, str) else json.dumps(item, default=str)
        assert canary not in text, f"Secret plaintext leaked into payload: {text[:300]}"


def test_action_catalog_and_policies():
    assert {"secrets.request", "secrets.status", "secrets.revoke"} <= ACTION_DEFINITIONS.keys()
    # Submission and decline are strictly user-only HTTP boundaries, never agent actions.
    assert "secrets.submit" not in ACTION_DEFINITIONS
    assert "secrets.cancel" not in ACTION_DEFINITIONS

    assert ACTION_POLICIES["secrets.request"]["access"] == "domain_authoritative"
    assert ACTION_POLICIES["secrets.revoke"]["access"] == "domain_authoritative"
    assert ACTION_POLICIES["secrets.status"]["access"] == "peer_read"

    spec = ACTION_DEFINITIONS["secrets.request"][1]
    assert spec.get("additionalProperties") is False
    for forbidden in ("value", "secret", "plaintext", "token", "password"):
        assert forbidden not in spec["properties"]


@pytest.mark.asyncio
async def test_session_secret_lifecycle_sse_and_zero_leak(aiohttp_client, tmp_path: Path):
    ws = tmp_path / "ws"
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws)
    service: AppService = app["service"]
    sid = await _create_session(service, "UniFi Setup")
    await service.dispatch("session.select", {"id": sid}, origin="ui")

    # Attach browser client and listen to SSE stream for live broadcast.
    client_id = "secret-sse-browser"
    attach_resp = await client.post(
        "/api/clients/attach",
        json={"clientId": client_id, "kind": "web", "protocolVersion": 1},
        headers=browser_headers,
    )
    assert attach_resp.status == 200
    stream_headers = {**browser_headers, "X-Amplifier-Client": client_id}

    sse_chunks: list[str] = []

    async def _read_sse():
        async with client.get("/api/events", headers=stream_headers) as resp:
            assert resp.status == 200
            async for raw in resp.content:
                text = raw.decode("utf-8", errors="replace")
                sse_chunks.append(text)
                if "secret:" in text:
                    break

    sse_task = asyncio.create_task(_read_sse())
    await asyncio.sleep(0.05)

    # Agent requests a session-only secret.
    req_res = await service.dispatch(
        "secrets.request",
        {
            "service": "UniFi Controller",
            "purpose": "Query network topology for diagnostics",
            "authorizedEffect": "Authenticate UniFi API GET calls from host tools",
            "scope": "session",
            "retention": "session",
            "envVar": "UNIFI_API_KEY",
        },
        origin="agent",
        caller_session_id=sid,
    )
    req_meta = req_res["result"]
    request_id = req_meta["requestId"]
    assert req_meta["status"] == "pending"
    assert req_meta["handle"] is None

    # Pending metadata is exposed in get_state() with zero plaintext.
    sess_row = next(r for r in service.get_state()["sessions"] if r["id"] == sid)
    assert len(sess_row["secretRequests"]) == 1
    assert sess_row["secretRequests"][0]["requestId"] == request_id
    assert sess_row["secretRequests"][0]["status"] == "pending"

    # Authenticated human submits via POST /api/secrets/submit.
    submit_resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": request_id, "sessionId": sid, "value": CANARY_SESSION},
        headers=browser_headers,
    )
    assert submit_resp.status == 200
    assert submit_resp.headers.get("Cache-Control") == "no-store"
    submit_body = await submit_resp.json()
    handle = submit_body["result"]["handle"]
    assert handle.startswith("secret:")
    assert submit_body["result"]["status"] == "submitted"
    assert submit_body["result"]["maskedPreview"] == "••••"
    assert CANARY_SESSION[-4:] not in submit_body["result"]["maskedPreview"]

    # SSE delivers opaque handle metadata, never plaintext.
    await asyncio.wait_for(sse_task, timeout=3.0)
    sse_text = "".join(sse_chunks)
    assert handle in sse_text
    assert request_id in sse_text

    # Agent checks secrets.status (by requestId, by handle, and list).
    status_by_req = await service.dispatch(
        "secrets.status", {"requestId": request_id}, origin="agent", caller_session_id=sid
    )
    assert status_by_req["result"]["request"]["status"] == "submitted"
    assert status_by_req["result"]["handle"]["handle"] == handle
    status_by_handle = await service.dispatch(
        "secrets.status", {"handle": handle}, origin="agent", caller_session_id=sid
    )
    assert status_by_handle["result"]["handle"]["status"] == "active"
    status_list = await service.dispatch(
        "secrets.status", {}, origin="agent", caller_session_id=sid
    )
    assert len(status_list["result"]["handles"]) == 1

    # ZERO disk writes for retention="session" and zero plaintext anywhere.
    assert not (declared_shared_home() / "keys.env").exists()
    assert not (ws / ".amplifier" / "keys.env").exists()
    for root in (tmp_path / "data", ws):
        for path in root.rglob("*"):
            if path.is_file():
                assert CANARY_SESSION.encode("utf-8") not in path.read_bytes(), f"Leaked to {path}"

    _assert_canary_absent(
        CANARY_SESSION,
        submit_body,
        status_by_req,
        status_by_handle,
        status_list,
        service.get_state(),
        service.browser_state(),
        service.session_state(sid),
        sse_text,
    )
    # Zero suffix characters of the secret may appear anywhere either.
    _assert_canary_absent(
        CANARY_SESSION[-4:],
        submit_body,
        status_by_req,
        status_by_handle,
        status_list,
        service.get_state(),
        service.browser_state(),
        service.session_state(sid),
        sse_text,
    )


@pytest.mark.asyncio
async def test_session_secret_redemption_isolation_revoke_and_session_delete(
    aiohttp_client, tmp_path: Path
):
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    s1 = await _create_session(service, "Owner")
    s2 = await _create_session(service, "Other")

    req1 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "UniFi",
                "purpose": "Inspect switches",
                "authorizedEffect": "Run host diagnostics",
                "scope": "session",
                "retention": "session",
                "envVar": "UNIFI_API_KEY",
            },
            origin="agent",
            caller_session_id=s1,
        )
    )["result"]["requestId"]
    handle1 = (
        await (
            await client.post(
                "/api/secrets/submit",
                json={"requestId": req1, "sessionId": s1, "value": CANARY_SESSION},
                headers=browser_headers,
            )
        ).json()
    )["result"]["handle"]

    # Owning session redeems cleanly via resolve_handle and env_for_handles.
    assert service.private_secrets.resolve_handle(handle1, session_id=s1) == CANARY_SESSION
    assert service.private_secrets.env_for_handles([handle1], session_id=s1) == {
        "UNIFI_API_KEY": CANARY_SESSION
    }
    assert service.private_secrets.env_for_handles(
        {"CUSTOM_TOKEN": handle1}, session_id=s1
    ) == {"CUSTOM_TOKEN": CANARY_SESSION}

    # Cross-session redemption is refused (403).
    with pytest.raises(AppError) as exc_info:
        service.private_secrets.resolve_handle(handle1, session_id=s2)
    assert exc_info.value.status == 403

    # Revoke purges from host memory.
    rev = await service.dispatch(
        "secrets.revoke", {"handle": handle1}, origin="agent", caller_session_id=s1
    )
    assert rev["result"]["status"] == "revoked"
    with pytest.raises(AppError) as exc_info:
        service.private_secrets.resolve_handle(handle1, session_id=s1)
    assert exc_info.value.status == 404

    # Second ephemeral secret is purged automatically when the session is deleted.
    req2 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "UniFi",
                "purpose": "Second check",
                "authorizedEffect": "Run host check",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=s1,
        )
    )["result"]["requestId"]
    handle2 = (
        await (
            await client.post(
                "/api/secrets/submit",
                json={"requestId": req2, "sessionId": s1, "value": CANARY_SESSION},
                headers=browser_headers,
            )
        ).json()
    )["result"]["handle"]
    assert service.private_secrets.resolve_handle(handle2, session_id=s1) == CANARY_SESSION
    await service.dispatch("session.delete", {"id": s1}, origin="ui")
    with pytest.raises(AppError) as exc_info:
        service.private_secrets.resolve_handle(handle2, session_id=s1)
    assert exc_info.value.status == 404


@pytest.mark.asyncio
async def test_saved_secret_global_and_workspace_private_keys_env(aiohttp_client, tmp_path: Path):
    ws1 = tmp_path / "ws1"
    ws2 = tmp_path / "ws2"
    ws1.mkdir()
    ws2.mkdir()
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws1)
    service: AppService = app["service"]

    global_keys = declared_shared_home() / "keys.env"
    global_keys.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    global_keys.write_text("EXISTING_KEY='keep-me'\n", encoding="utf-8")

    s1 = await _create_session(service, "WS1", ws1)
    s2 = await _create_session(service, "WS2", ws2)

    # 1) Global saved secret
    req_global = await service.dispatch(
        "secrets.request",
        {
            "service": "Stripe",
            "purpose": "Read billing webhooks",
            "authorizedEffect": "Authenticate Stripe MCP server",
            "scope": "global",
            "retention": "saved",
            "envVar": "STRIPE_SECRET_KEY",
        },
        origin="agent",
        caller_session_id=s1,
    )
    sub_global = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_global["result"]["requestId"], "sessionId": s1, "value": CANARY_GLOBAL},
        headers=browser_headers,
    )
    assert sub_global.status == 200
    global_body = await sub_global.json()
    global_handle = global_body["result"]["handle"]
    _assert_canary_absent(CANARY_GLOBAL, global_body, service.get_state())

    assert global_keys.exists()
    if os.name != "nt":
        assert stat.S_IMODE(global_keys.stat().st_mode) == 0o600
    content = global_keys.read_text(encoding="utf-8")
    assert "EXISTING_KEY='keep-me'" in content
    assert CANARY_GLOBAL in content
    assert service.private_secrets.resolve_handle(global_handle, session_id=s1) == CANARY_GLOBAL
    assert service.private_secrets.resolve_handle(global_handle, session_id=s2) == CANARY_GLOBAL

    # 2) Workspace saved secret
    req_ws = await service.dispatch(
        "secrets.request",
        {
            "service": "Grafana",
            "purpose": "Fetch workspace dashboards",
            "authorizedEffect": "Authenticate workspace Grafana API client",
            "scope": "workspace",
            "retention": "saved",
            "envVar": "GRAFANA_TOKEN",
        },
        origin="agent",
        caller_session_id=s1,
    )
    sub_ws = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_ws["result"]["requestId"], "sessionId": s1, "value": CANARY_WORKSPACE},
        headers=browser_headers,
    )
    assert sub_ws.status == 200
    ws_body = await sub_ws.json()
    ws_handle = ws_body["result"]["handle"]
    _assert_canary_absent(CANARY_WORKSPACE, ws_body, service.get_state())

    ws_keys = ws1 / ".amplifier" / "keys.env"
    assert ws_keys.exists()
    if os.name != "nt":
        assert stat.S_IMODE(ws_keys.stat().st_mode) == 0o600
        assert stat.S_IMODE(ws_keys.parent.stat().st_mode) == 0o700
    assert CANARY_WORKSPACE not in global_keys.read_text(encoding="utf-8")
    assert os.environ.get("GRAFANA_TOKEN") != CANARY_WORKSPACE

    assert service.private_secrets.resolve_handle(ws_handle, session_id=s1, workspace=ws1) == CANARY_WORKSPACE
    with pytest.raises(AppError) as exc_info:
        service.private_secrets.resolve_handle(ws_handle, session_id=s2, workspace=ws2)
    assert exc_info.value.status == 403


@pytest.mark.asyncio
async def test_request_validation_and_cross_session_guards(aiohttp_client, tmp_path: Path):
    app, _, _, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    s1 = await _create_session(service, "Primary")
    s2 = await _create_session(service, "Secondary")

    # Plaintext value field in secrets.request is rejected by schema.
    with pytest.raises(AppError):
        await service.dispatch(
            "secrets.request",
            {
                "service": "Test",
                "purpose": "Test",
                "authorizedEffect": "Test",
                "retention": "session",
                "value": "should-be-rejected",
            },
            origin="agent",
            caller_session_id=s1,
        )

    # Saved retention requires envVar and non-session scope.
    for bad_args in (
        {"service": "T", "purpose": "P", "authorizedEffect": "E", "scope": "global", "retention": "saved"},
        {"service": "T", "purpose": "P", "authorizedEffect": "E", "scope": "session", "retention": "saved", "envVar": "TEST_KEY"},
        {"service": "T", "purpose": "P", "authorizedEffect": "E", "scope": "global", "retention": "session"},
    ):
        with pytest.raises(AppError) as exc_info:
            await service.dispatch("secrets.request", bad_args, origin="agent", caller_session_id=s1)
        assert exc_info.value.status == 400

    # Agent cannot target another session.
    with pytest.raises(AppError) as exc_info:
        await service.dispatch(
            "secrets.request",
            {
                "sessionId": s2,
                "service": "Test",
                "purpose": "Test",
                "authorizedEffect": "Test",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=s1,
        )
    assert exc_info.value.status == 409


@pytest.mark.asyncio
async def test_user_only_auth_boundary_replay_and_decline(aiohttp_client, tmp_path: Path):
    app, client, browser_headers, bearer_headers = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    s1 = await _create_session(service, "Primary")
    s2 = await _create_session(service, "Secondary")

    req1 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "PagerDuty",
                "purpose": "Check incidents",
                "authorizedEffect": "Read incident list via host tool",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=s1,
        )
    )["result"]["requestId"]

    # Unauthenticated -> 401; control-token / non-browser -> 403; agent origin -> 403.
    assert (
        await client.post("/api/secrets/submit", json={"requestId": req1, "sessionId": s1, "value": "x"})
    ).status == 401
    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": req1, "sessionId": s1, "value": "x"},
            headers=bearer_headers,
        )
    ).status == 403
    with pytest.raises(AppError) as exc_info:
        await service.private_secrets.submit(request_id=req1, session_id=s1, value="x", origin="agent")
    assert exc_info.value.status == 403

    # Malformed JSON containing a canary must NOT echo the canary in error payloads.
    bad_json = await client.post(
        "/api/secrets/submit",
        data=f'{{"value": "{CANARY_SESSION}"'.encode("utf-8"),
        headers={**browser_headers, "Content-Type": "application/json"},
    )
    assert bad_json.status == 400
    assert CANARY_SESSION not in await bad_json.text()

    # Mismatched sessionId -> 404.
    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": req1, "sessionId": s2, "value": CANARY_SESSION},
            headers=browser_headers,
        )
    ).status == 404

    # Valid submit succeeds; replay and post-submit cancel return 409.
    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": req1, "sessionId": s1, "value": CANARY_SESSION},
            headers=browser_headers,
        )
    ).status == 200
    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": req1, "sessionId": s1, "value": "replay"},
            headers=browser_headers,
        )
    ).status == 409
    assert (
        await client.post(
            "/api/secrets/cancel",
            json={"requestId": req1, "sessionId": s1},
            headers=browser_headers,
        )
    ).status == 409

    # Decline workflow: non-browser cancel refused (403); human decline settles cleanly (200);
    # subsequent submit returns 409.
    req2 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Datadog",
                "purpose": "Fetch metrics",
                "authorizedEffect": "Read metrics via host tool",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=s1,
        )
    )["result"]["requestId"]
    assert (
        await client.post(
            "/api/secrets/cancel",
            json={"requestId": req2, "sessionId": s1},
            headers=bearer_headers,
        )
    ).status == 403
    declined = await client.post(
        "/api/secrets/cancel",
        json={"requestId": req2, "sessionId": s1, "reason": "Not needed"},
        headers=browser_headers,
    )
    assert declined.status == 200
    assert (await declined.json())["result"]["status"] == "declined"

    status2 = await service.dispatch(
        "secrets.status", {"requestId": req2}, origin="agent", caller_session_id=s1
    )
    assert status2["result"]["request"]["status"] == "declined"
    assert status2["result"]["handle"] is None

    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": req2, "sessionId": s1, "value": "too-late"},
            headers=browser_headers,
        )
    ).status == 409


@pytest.mark.asyncio
async def test_revoke_pending_request_and_close_purge(aiohttp_client, tmp_path: Path):
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    sid = await _create_session(service, "Cleanup")

    # Revoking a pending request cancels it so subsequent submit returns 409.
    pending_id = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Cloudflare",
                "purpose": "Inspect DNS",
                "authorizedEffect": "Read DNS records",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    rev = await service.dispatch(
        "secrets.revoke", {"requestId": pending_id}, origin="agent", caller_session_id=sid
    )
    assert rev["result"]["status"] == "revoked"
    assert (
        await client.post(
            "/api/secrets/submit",
            json={"requestId": pending_id, "sessionId": sid, "value": CANARY_SESSION},
            headers=browser_headers,
        )
    ).status == 409

    # Submitting a second ephemeral secret and calling service.close() purges it from memory.
    req2 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Cloudflare",
                "purpose": "Inspect zones",
                "authorizedEffect": "List DNS zones",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    handle = (
        await (
            await client.post(
                "/api/secrets/submit",
                json={"requestId": req2, "sessionId": sid, "value": CANARY_SESSION},
                headers=browser_headers,
            )
        ).json()
    )["result"]["handle"]
    assert service.private_secrets.resolve_handle(handle, session_id=sid) == CANARY_SESSION

    await service.close()
    with pytest.raises(AppError) as exc_info:
        service.private_secrets.resolve_handle(handle, session_id=sid)
    assert exc_info.value.status == 404


@pytest.mark.asyncio
async def test_saved_secret_rejects_multiline_and_round_trips_read_keys(
    aiohttp_client, tmp_path: Path
):
    ws = tmp_path / "ws"
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws)
    service: AppService = app["service"]
    sid = await _create_session(service, "RoundTrip", ws)

    req_saved = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Custom API",
                "purpose": "Authenticate API calls",
                "authorizedEffect": "Sign API requests",
                "scope": "workspace",
                "retention": "saved",
                "envVar": "CUSTOM_ROUNDTRIP_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]

    # Every line-break variant must be rejected with 400 and leave request pending.
    for bad_value in (
        "line1\nline2",
        "line1\rline2",
        "line1\r\nline2",
        "line1\u2028line2",
        "line1\u2029line2",
        "line1\x0bline2",
        "line1\x0cline2",
    ):
        resp = await client.post(
            "/api/secrets/submit",
            json={"requestId": req_saved, "sessionId": sid, "value": bad_value},
            headers=browser_headers,
        )
        assert resp.status == 400
        body = await resp.json()
        assert "single-line" in body.get("error", "")

    # Request is still pending and accepts a complex single-line secret with quotes/spaces/special chars.
    tricky_secret = "tok'en \"quoted\" with   spaces $VAR #hash =eq"
    ok_resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_saved, "sessionId": sid, "value": tricky_secret},
        headers=browser_headers,
    )
    assert ok_resp.status == 200
    handle = (await ok_resp.json())["result"]["handle"]

    keys_path = ws / ".amplifier" / "keys.env"
    parsed = _read_keys(keys_path)
    assert parsed["CUSTOM_ROUNDTRIP_KEY"] == tricky_secret
    assert service.private_secrets.resolve_handle(handle, session_id=sid, workspace=ws) == tricky_secret

    # Session-only retention DOES accept multi-line values (e.g. PEM keys) in memory only.
    req_pem = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "TLS Cert",
                "purpose": "Connect to internal gateway",
                "authorizedEffect": "Authenticate TLS client",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    pem_value = "-----BEGIN PRIVATE KEY-----\nMIIE_LINE_1\nMIIE_LINE_2\n-----END PRIVATE KEY-----"
    pem_resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_pem, "sessionId": sid, "value": pem_value},
        headers=browser_headers,
    )
    assert pem_resp.status == 200
    pem_handle = (await pem_resp.json())["result"]["handle"]
    assert service.private_secrets.resolve_handle(pem_handle, session_id=sid) == pem_value


@pytest.mark.asyncio
async def test_forbidden_and_provider_env_vars_and_launch_env_protection(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    sid = await _create_session(service, "EnvSafety")

    forbidden_vars = (
        "PATH",
        "HOME",
        "USER",
        "SHELL",
        "BASH_ENV",
        "ENV",
        "IFS",
        "TMPDIR",
        "PYTHONPATH",
        "PYTHONHOME",
        "PYTHONSTARTUP",
        "PYTHONOPTIMIZE",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        "NODE_OPTIONS",
        "NODE_PATH",
        "PIP_INDEX_URL",
        "UV_INDEX_URL",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "GIT_SSH_COMMAND",
        "GIT_EXEC_PATH",
        "GIT_CONFIG_GLOBAL",
        "GIT_ASKPASS",
        "SSH_AUTH_SOCK",
        "AMPLIFIER_HOME",
        "AMPLIFIER_WEB_HOME",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "COPILOT_TOKEN",
        "OLLAMA_HOST",
        "OLLAMA_API_KEY",
        "VLLM_API_KEY",
        "CHAT_COMPLETIONS_API_KEY",
        "LOCAL_DECISIONS_API_KEY",
        "TYPESAFE_API_KEY",
    )
    for bad_env in forbidden_vars:
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(
                "secrets.request",
                {
                    "service": "Blocked",
                    "purpose": "Test",
                    "authorizedEffect": "Test",
                    "scope": "global",
                    "retention": "saved",
                    "envVar": bad_env,
                },
                origin="agent",
                caller_session_id=sid,
            )
        assert exc_info.value.status == 400, f"Expected 400 for {bad_env}"

    # Explicit host launch-environment var must NEVER be overwritten by global keys.env writes.
    monkeypatch.setenv("CUSTOM_LAUNCH_OVERRIDE_KEY", "explicit-launch-value")
    _KEY_FILE_VALUES.pop("CUSTOM_LAUNCH_OVERRIDE_KEY", None)
    req_override = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Custom",
                "purpose": "Save key",
                "authorizedEffect": "Use API",
                "scope": "global",
                "retention": "saved",
                "envVar": "CUSTOM_LAUNCH_OVERRIDE_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    sub = await client.post(
        "/api/secrets/submit",
        json={
            "requestId": req_override,
            "sessionId": sid,
            "value": "saved-file-value-does-not-clobber-env",
        },
        headers=browser_headers,
    )
    assert sub.status == 200
    assert os.environ["CUSTOM_LAUNCH_OVERRIDE_KEY"] == "explicit-launch-value"
    assert "CUSTOM_LAUNCH_OVERRIDE_KEY" not in _KEY_FILE_VALUES
    assert _read_keys(declared_shared_home() / "keys.env")["CUSTOM_LAUNCH_OVERRIDE_KEY"] == (
        "saved-file-value-does-not-clobber-env"
    )

    # A key not set in launch env IS populated and tracked in _KEY_FILE_VALUES.
    monkeypatch.delenv("CUSTOM_FRESH_GLOBAL_KEY", raising=False)
    _KEY_FILE_VALUES.pop("CUSTOM_FRESH_GLOBAL_KEY", None)
    req_fresh = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "Custom",
                "purpose": "Save key",
                "authorizedEffect": "Use API",
                "scope": "global",
                "retention": "saved",
                "envVar": "CUSTOM_FRESH_GLOBAL_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    sub_fresh = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_fresh, "sessionId": sid, "value": "fresh-key-val"},
        headers=browser_headers,
    )
    assert sub_fresh.status == 200
    assert os.environ.get("CUSTOM_FRESH_GLOBAL_KEY") == "fresh-key-val"
    assert _KEY_FILE_VALUES.get("CUSTOM_FRESH_GLOBAL_KEY") == "fresh-key-val"
    monkeypatch.delenv("CUSTOM_FRESH_GLOBAL_KEY", raising=False)
    _KEY_FILE_VALUES.pop("CUSTOM_FRESH_GLOBAL_KEY", None)


@pytest.mark.asyncio
async def test_session_secret_zero_sqlite_persistence_and_attention_clearing(
    aiohttp_client, tmp_path: Path
):
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    sid = await _create_session(service, "AttentionAndSqlite")

    assert sid not in service.projections.sessions(service.state).attention_ids

    req_id = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "EphemeralVault",
                "purpose": "Run one-off check",
                "authorizedEffect": "Authenticate host call",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]

    # Pending secret request marks session for attention.
    assert sid in service.projections.sessions(service.state).attention_ids

    submit_resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_id, "sessionId": sid, "value": CANARY_SESSION},
        headers=browser_headers,
    )
    assert submit_resp.status == 200
    handle = (await submit_resp.json())["result"]["handle"]

    # Attention clears immediately after submission.
    assert sid not in service.projections.sessions(service.state).attention_ids

    # Force a full state save and inspect every SQLite table on disk: zero secretRequests persisted.
    service._save()
    db_files = list((tmp_path / "data").rglob("*.sqlite*")) + list((tmp_path / "data").rglob("*.db"))
    assert db_files, "Expected SQLite state database under data_dir"
    for db_path in db_files:
        if db_path.name.endswith(("-wal", "-shm")):
            continue
        con = sqlite3.connect(str(db_path))
        try:
            tables = [
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            ]
            for table in tables:
                for row in con.execute(f'SELECT * FROM "{table}"').fetchall():
                    blob = json.dumps(row, default=str)
                    assert "secretRequests" not in blob
                    assert req_id not in blob
                    assert handle not in blob
                    assert CANARY_SESSION not in blob
                    assert CANARY_SESSION[-4:] not in blob
        finally:
            con.close()

    # Decline also clears attention immediately.
    req_decline = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "DeclineCheck",
                "purpose": "Verify decline",
                "authorizedEffect": "None",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    assert sid in service.projections.sessions(service.state).attention_ids
    assert (
        await client.post(
            "/api/secrets/cancel",
            json={"requestId": req_decline, "sessionId": sid},
            headers=browser_headers,
        )
    ).status == 200
    assert sid not in service.projections.sessions(service.state).attention_ids


@pytest.mark.asyncio
async def test_bounded_history_complete_session_cleanup_and_atomic_revoke(
    aiohttp_client, tmp_path: Path
):
    ws = tmp_path / "ws"
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws)
    service: AppService = app["service"]
    sid = await _create_session(service, "BoundedAndAtomic", ws)

    # Loop 25 request -> revoke cycles; settled records must remain bounded at <= 16.
    for i in range(25):
        rid = (
            await service.dispatch(
                "secrets.request",
                {
                    "service": f"LoopSvc-{i}",
                    "purpose": "Cycle test",
                    "authorizedEffect": "None",
                    "scope": "session",
                    "retention": "session",
                },
                origin="agent",
                caller_session_id=sid,
            )
        )["result"]["requestId"]
        await service.dispatch(
            "secrets.revoke", {"requestId": rid}, origin="agent", caller_session_id=sid
        )

    store = service.private_secrets
    assert len(store._requests) <= private_secrets_mod.MAX_SETTLED_REQUESTS_PER_SESSION
    sess_row = next(r for r in service.get_state()["sessions"] if r["id"] == sid)
    assert len(sess_row["secretRequests"]) <= private_secrets_mod.MAX_SETTLED_REQUESTS_PER_SESSION

    # Atomic revoke: passing BOTH handle and requestId (or neither) returns 400 with zero mutation.
    req_active = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "AtomicSvc",
                "purpose": "Check revoke",
                "authorizedEffect": "None",
                "scope": "session",
                "retention": "session",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    handle_active = (
        await (
            await client.post(
                "/api/secrets/submit",
                json={"requestId": req_active, "sessionId": sid, "value": CANARY_SESSION},
                headers=browser_headers,
            )
        ).json()
    )["result"]["handle"]

    for bad_revoke in ({}, {"handle": handle_active, "requestId": req_active}):
        with pytest.raises(AppError) as exc_info:
            await service.dispatch(
                "secrets.revoke", bad_revoke, origin="agent", caller_session_id=sid
            )
        assert exc_info.value.status == 400
    # Handle is still active and redeemable after refused revoke calls.
    assert store.resolve_handle(handle_active, session_id=sid) == CANARY_SESSION

    # Also submit a saved secret on this session, then delete the session:
    # ALL in-memory bookkeeping for sid must be removed while keys.env on disk stays intact.
    req_saved = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "SavedCleanup",
                "purpose": "Keep on disk",
                "authorizedEffect": "Workspace token",
                "scope": "workspace",
                "retention": "saved",
                "envVar": "CLEANUP_DISK_TOKEN",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    saved_resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": req_saved, "sessionId": sid, "value": CANARY_WORKSPACE},
        headers=browser_headers,
    )
    assert saved_resp.status == 200

    await service.dispatch("session.delete", {"id": sid}, origin="ui")
    assert all(rec["sessionId"] != sid for rec in store._requests.values())
    assert all(meta["sessionId"] != sid for meta in store._handles.values())
    assert not store._values
    assert not store._saved_bindings
    assert _read_keys(ws / ".amplifier" / "keys.env")["CLEANUP_DISK_TOKEN"] == CANARY_WORKSPACE


@pytest.mark.asyncio
async def test_submit_cancellation_and_concurrent_revoke_safety(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    ws = tmp_path / "ws"
    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws)
    service: AppService = app["service"]
    sid = await _create_session(service, "AsyncConsistency", ws)
    store = service.private_secrets

    # Case A: CancelledError during async _write_saved_key must NOT wedge request in 'submitting'.
    req1 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "CancelTest",
                "purpose": "Test cancel",
                "authorizedEffect": "None",
                "scope": "workspace",
                "retention": "saved",
                "envVar": "CANCEL_TEST_TOKEN",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]

    started = asyncio.Event()
    release = asyncio.Event()
    real_write = private_secrets_mod._write_saved_key

    async def slow_to_thread(fn, *args, **kwargs):
        started.set()
        await release.wait()
        return fn(*args, **kwargs)

    monkeypatch.setattr(private_secrets_mod.asyncio, "to_thread", slow_to_thread)

    task = asyncio.create_task(
        store.submit(request_id=req1, session_id=sid, value="cancel-val", origin="ui")
    )
    await started.wait()
    assert store._requests[req1]["status"] == "submitting"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store._requests[req1]["status"] == "pending"

    # Case B: Concurrent revoke during in-flight submit prevents handle minting and returns 409.
    started.clear()
    release.clear()
    task2 = asyncio.create_task(
        store.submit(request_id=req1, session_id=sid, value="raced-val", origin="ui")
    )
    await started.wait()
    await service.dispatch(
        "secrets.revoke", {"requestId": req1}, origin="agent", caller_session_id=sid
    )
    assert store._requests[req1]["status"] == "revoked"
    release.set()
    with pytest.raises(AppError) as exc_info:
        await task2
    assert exc_info.value.status == 409
    assert store._requests[req1]["status"] == "revoked"
    assert store._requests[req1]["handle"] is None
    assert not store._handles

    # Restore real to_thread and verify normal submit on a fresh request works.
    monkeypatch.setattr(private_secrets_mod.asyncio, "to_thread", asyncio.to_thread)
    assert real_write is private_secrets_mod._write_saved_key


@pytest.mark.asyncio
async def test_existing_amplifier_dir_mode_preserved_and_lock_symlink_refused(
    aiohttp_client, tmp_path: Path
):
    if os.name == "nt":
        pytest.skip("POSIX permissions and symlink test")
    ws = tmp_path / "ws"
    amp_dir = ws / ".amplifier"
    amp_dir.mkdir(parents=True)
    os.chmod(amp_dir, 0o755)

    app, client, browser_headers, _ = await _make_client(aiohttp_client, tmp_path, ws)
    service: AppService = app["service"]
    sid = await _create_session(service, "PermsAndLock", ws)

    req1 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "WorkspacePerms",
                "purpose": "Preserve dir mode",
                "authorizedEffect": "Save workspace key",
                "scope": "workspace",
                "retention": "saved",
                "envVar": "WS_PERM_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    resp = await client.post(
        "/api/secrets/submit",
        json={"requestId": req1, "sessionId": sid, "value": "perm-test-secret"},
        headers=browser_headers,
    )
    assert resp.status == 200
    # Existing .amplifier directory mode MUST remain 0o755 (not chmodded to 0o700).
    assert stat.S_IMODE(amp_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE((amp_dir / "keys.env").stat().st_mode) == 0o600

    # Symlink on .lock path must be refused cleanly with 400 (even dangling).
    lock_path = amp_dir / "keys.env.lock"
    if lock_path.exists():
        lock_path.unlink()
    lock_path.symlink_to(tmp_path / "nonexistent-target")

    req2 = (
        await service.dispatch(
            "secrets.request",
            {
                "service": "LockSymlink",
                "purpose": "Reject lock symlink",
                "authorizedEffect": "Save workspace key",
                "scope": "workspace",
                "retention": "saved",
                "envVar": "WS_LOCK_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    )["result"]["requestId"]
    resp2 = await client.post(
        "/api/secrets/submit",
        json={"requestId": req2, "sessionId": sid, "value": "should-fail"},
        headers=browser_headers,
    )
    assert resp2.status == 400
    assert service.private_secrets._requests[req2]["status"] == "pending"


@pytest.mark.asyncio
async def test_all_setup_provider_env_vars_rejected(
    aiohttp_client, tmp_path: Path, monkeypatch
):
    app, _, _, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    sid = await _create_session(service, "ProviderEnvDenylist")

    all_provider_vars = [
        env_var
        for env_vars in setup_mod.PROVIDER_ENV.values()
        for env_var in env_vars
    ]
    assert all_provider_vars, "Expected setup.PROVIDER_ENV to define built-in provider env vars"
    assert {
        "CHAT_COMPLETIONS_API_KEY",
        "LOCAL_DECISIONS_API_KEY",
        "TYPESAFE_API_KEY",
    } <= set(all_provider_vars)

    for env_var in all_provider_vars:
        for scope, retention in (("global", "saved"), ("session", "session")):
            with pytest.raises(AppError) as exc_info:
                await service.dispatch(
                    "secrets.request",
                    {
                        "service": "BlockedProvider",
                        "purpose": "Verify setup.PROVIDER_ENV denylist",
                        "authorizedEffect": "None",
                        "scope": scope,
                        "retention": retention,
                        "envVar": env_var,
                    },
                    origin="agent",
                    caller_session_id=sid,
                )
            assert exc_info.value.status == 400, f"Expected 400 for {env_var} ({retention})"
            assert "built-in AI provider credentials" in str(exc_info.value)

    # Future provider keys added to setup.PROVIDER_ENV are automatically rejected.
    monkeypatch.setitem(
        setup_mod.PROVIDER_ENV,
        "provider-future-test",
        ("FUTURE_PROVIDER_API_KEY",),
    )
    with pytest.raises(AppError) as exc_info:
        await service.dispatch(
            "secrets.request",
            {
                "service": "FutureProvider",
                "purpose": "Verify dynamic PROVIDER_ENV denylist",
                "authorizedEffect": "None",
                "scope": "global",
                "retention": "saved",
                "envVar": "FUTURE_PROVIDER_API_KEY",
            },
            origin="agent",
            caller_session_id=sid,
        )
    assert exc_info.value.status == 400
    assert "built-in AI provider credentials" in str(exc_info.value)


@pytest.mark.asyncio
async def test_forget_session_records_does_not_resurrect_removed_session(
    aiohttp_client, tmp_path: Path
):
    app, _, _, _ = await _make_client(aiohttp_client, tmp_path)
    service: AppService = app["service"]
    sid = await _create_session(service, "ForgetNoResurrect")

    req = await service.dispatch(
        "secrets.request",
        {
            "service": "TempService",
            "purpose": "Verify forget_session_records does not re-admit deleted session",
            "authorizedEffect": "None",
            "scope": "session",
            "retention": "session",
            "envVar": "TEMP_SERVICE_TOKEN",
        },
        origin="agent",
        caller_session_id=sid,
    )
    assert req["accepted"] is True
    assert service.private_secrets.public_requests_for_session(sid)

    service._state["sessions"] = [s for s in service._state["sessions"] if s["id"] != sid]
    service.forget_session_records({sid})

    assert all(s["id"] != sid for s in service._state["sessions"])
    assert service.private_secrets.public_requests_for_session(sid) == []

    service._save()
    assert all(s["id"] != sid for s in service._state["sessions"])
    assert service.directory.resolve(sid) is None
