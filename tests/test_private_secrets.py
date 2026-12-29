"""Tests for host-owned private non-provider secret intake (#3316)."""
from __future__ import annotations

import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from test_service import Runtime

from amplifier_web.auth import SESSION_COOKIE, new_session
from amplifier_web.errors import AppError
from amplifier_web.host.config import declared_shared_home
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
    assert submit_body["result"]["maskedPreview"] == f"••••{CANARY_SESSION[-4:]}"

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

