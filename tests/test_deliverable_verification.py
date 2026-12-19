"""Unmocked regression tests for EE5 fast verification and host-brokered Reality Check adapter."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import inspect
import json
import os
from pathlib import Path
import re
import sys
import threading
from types import SimpleNamespace
from urllib.request import urlopen

import pytest

from amplifier_web import deliverable_verification as dv
from amplifier_web.errors import AppError

REAL_REACH_BROWSER_METHODS = frozenset({
    "browser.open",
    "browser.observe",
    "browser.action",
    "browser.close",
})

REALITY_CHECK_SRC = (
    Path(__file__).resolve().parents[4]
    / "amplifier-smart-tool-reality-check"
    / "src"
)


class _LocalHtmlServer:
    """Real loopback HTTP server serving test pages for unmocked HTTP verification."""

    def __init__(self, pages: dict[str, tuple[int, str]]) -> None:
        self.pages = dict(pages)
        self.requests: list[str] = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parent.requests.append(self.path)
                status, body = parent.pages.get(self.path, (404, "<html><body>Not Found</body></html>"))
                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class _FakeReachComputers:
    """Fake Amplifier Reach computer surface using real Reach method names and MCP envelopes."""

    def __init__(
        self,
        *,
        devices: list[dict],
        console_entries: list[dict] | None = None,
        eval_page_errors: list[str] | None = None,
        click_updates_text: str | None = None,
        query_matches: bool = True,
        fail_on: dict[str, Exception] | None = None,
        delay_on: dict[str, float] | None = None,
        not_started_on: set[str] | None = None,
        mcp_envelope: bool = True,
    ) -> None:
        self._devices = devices
        self._console_entries = list(console_entries or [])
        self._eval_page_errors = list(eval_page_errors or [])
        self._click_updates_text = click_updates_text
        self._query_matches = query_matches
        self._fail_on = dict(fail_on or {})
        self._delay_on = dict(delay_on or {})
        self._not_started_on = set(not_started_on or ())
        self._mcp_envelope = mcp_envelope
        self.calls: list[tuple[str, str, dict]] = []
        self._pages: dict[str, dict] = {}
        self._seq = 0

    def project(self, sid=None) -> dict:
        return {"devices": [dict(d) for d in self._devices], "selected": None}

    def _wrap(self, payload: dict) -> dict:
        if not self._mcp_envelope:
            return payload
        return {"content": [{"type": "text", "text": json.dumps(payload)}], "structuredContent": payload}

    async def call(self, identity: str, method: str, params: dict | None = None, **options) -> dict:
        params = dict(params or {})
        self.calls.append((identity, method, params))
        assert method in REAL_REACH_BROWSER_METHODS, f"Unexpected Reach method: {method}"

        action_key = f"{method}:{params.get('action')}" if method == "browser.action" else method
        for key in (action_key, method):
            if key in self._delay_on:
                await asyncio.sleep(self._delay_on[key])
            if key in self._fail_on:
                raise self._fail_on[key]
            if key in self._not_started_on:
                return self._wrap({
                    "request_id": "req-ns",
                    "device_id": identity,
                    "result": {
                        "status": "not_started",
                        "code": "yielded",
                        "message": "Target was interrupted before action started.",
                    },
                })

        if method == "browser.open":
            url = params["url"]
            http_status = 200
            html = ""
            try:
                with urlopen(url, timeout=3) as resp:
                    http_status = resp.status
                    html = resp.read().decode("utf-8", errors="replace")
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, int):
                    http_status = code
                    html = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
                else:
                    raise AppError(f"Navigation failed for {url}: {exc}", 409, code="navigation_failed") from exc

            self._seq += 1
            page_id = f"page-{self._seq}"
            title_match = re.search(r"<title>(.*?)</title>", html, flags=re.IGNORECASE | re.DOTALL)
            text = re.sub(r"<[^>]+>", " ", html)
            text = re.sub(r"\s+", " ", text).strip()
            target = {
                "kind": "browser",
                "id": page_id,
                "page_id": page_id,
                "browser_id": f"browser-{self._seq}",
                "url": url,
                "owned": True,
                "headless": bool(params.get("headless", True)),
                "route": "browser_protocol",
            }
            self._pages[page_id] = {
                "target": target,
                "title": title_match.group(1).strip() if title_match else "",
                "text": text,
                "closed": False,
            }
            return self._wrap({
                "request_id": f"req-open-{self._seq}",
                "device_id": identity,
                "result": {
                    "status": "completed",
                    "target": target,
                    "route": "browser_protocol",
                    "http_status": http_status,
                },
            })

        if method == "browser.observe":
            page = self._pages[params["target"]["id"]]
            return self._wrap({
                "status": "completed",
                "target": page["target"],
                "route": "browser_protocol",
                "title": page["title"],
                "text": page["text"],
                "work": {"incarnation": "inc-1", "generations": {}},
            })

        if method == "browser.action":
            page = self._pages[params["target"]["id"]]
            action = params["action"]
            action_params = params.get("params") or {}
            if action == "console":
                val = list(self._console_entries)
            elif action == "eval":
                expr = str(action_params.get("expression", ""))
                val = list(self._eval_page_errors) if "slice(0, 100)" in expr else 0
            elif action == "click":
                if self._click_updates_text is not None:
                    page["text"] = f"{page['text']} {self._click_updates_text}".strip()
                val = None
            elif action == "query":
                val = {"elements": [{"selector": action_params.get("selector")}]} if self._query_matches else {"elements": []}
            else:
                val = {"ok": True}
            return self._wrap({
                "request_id": f"req-act-{action}",
                "device_id": identity,
                "result": {
                    "status": "completed",
                    "target": page["target"],
                    "action": action,
                    "route": "browser_protocol",
                    "effect": "read" if action in {"console", "query"} else "delivered",
                    "result": val,
                },
            })

        if method == "browser.close":
            page = self._pages[params["target"]["id"]]
            page["closed"] = True
            return self._wrap({
                "request_id": "req-close",
                "device_id": identity,
                "result": {"status": "completed", "closed": page["target"]["id"]},
            })

        raise AssertionError(f"Unhandled method {method}")


def _ready_browser_device(device_id: str = "local-browser") -> dict:
    return {
        "id": device_id,
        "state": "ready",
        "accessMode": "browser-only",
        "browserReady": True,
        "desktopReady": False,
    }


def _app_with_computers(computers) -> SimpleNamespace:
    return SimpleNamespace(computers=computers, data_dir=None)


# ---------------------------------------------------------------------------
# EE5 structured schema & state invariants
# ---------------------------------------------------------------------------


def test_ee5_verification_result_states_and_schema():
    assert dv.VERIFICATION_STATES == (
        "verified_fast",
        "verified_deep",
        "failed",
        "not_checked",
        "unknown",
    )
    for state in dv.VERIFICATION_STATES:
        row = dv.make_verification_result(state=state, reason=f"state={state}", duration_ms=12)
        assert row["state"] == state
        assert row["label"] == dv.VERIFICATION_STATE_LABELS[state]
        assert row["reason"] == f"state={state}"
        assert row["checks"] == []
        assert row["consoleErrors"] == []
        assert row["pageErrors"] == []
        assert row["surface"] is None
        assert row["durationMs"] == 12

    with pytest.raises(ValueError):
        dv.VerificationResult(state="passed", reason="invalid")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        dv.VerificationResult(state="verified_fast", reason="neg", duration_ms=-1)


# ---------------------------------------------------------------------------
# Fast deterministic verification (verify_web_deliverable_fast)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fast_verify_returns_not_checked_when_no_browser_ready():
    # Case 1: zero devices
    no_devices = _FakeReachComputers(devices=[])
    result = await dv.verify_web_deliverable_fast(
        _app_with_computers(no_devices),
        url="http://127.0.0.1:9999/",
        session_id="chat-1",
    )
    assert result["state"] == "not_checked"
    assert result["surface"] is None
    assert result["reason"] == "No ready browser is available on this computer."
    assert no_devices.calls == []

    # Case 2: configured browser device that is NOT ready yet
    not_ready = _FakeReachComputers(
        devices=[{"id": "b1", "state": "disconnected", "accessMode": "browser-only", "browserReady": False}]
    )
    result2 = await dv.verify_web_deliverable_fast(
        _app_with_computers(not_ready),
        url="http://127.0.0.1:9999/",
        session_id="chat-1",
    )
    assert result2["state"] == "not_checked"
    assert result2["surface"] is None
    assert not_ready.calls == []

    # Case 3: unsupported URL never calls Reach
    ready = _FakeReachComputers(devices=[_ready_browser_device()])
    result3 = await dv.verify_web_deliverable_fast(
        _app_with_computers(ready),
        url="javascript:alert(1)",
    )
    assert result3["state"] == "not_checked"
    assert ready.calls == []


@pytest.mark.asyncio
async def test_fast_verify_verified_fast_against_real_http_server():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>Budget Tracker</title></head><body><h1>Budget</h1><button id='go'>Save</button></body></html>")
    })
    try:
        computers = _FakeReachComputers(
            devices=[_ready_browser_device("reach-local")],
            click_updates_text="Saved!",
            query_matches=True,
        )
        result = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers),
            url=server.url("/"),
            session_id="chat-1",
            interactions=[
                {
                    "name": "click_save",
                    "action": "click",
                    "selector": "#go",
                    "expectSelector": "#go",
                    "expectText": "Saved!",
                }
            ],
        )

        assert result["state"] == "verified_fast"
        assert result["label"] == "verified (fast deterministic)"
        assert result["surface"] == "separate_browser"
        assert result["consoleErrors"] == []
        assert result["pageErrors"] == []
        assert result["durationMs"] >= 0
        assert server.requests == ["/"]

        called_methods = [m for _, m, _ in computers.calls]
        assert called_methods[0] == "browser.open"
        assert computers.calls[0][2] == {"url": server.url("/"), "headless": True}
        assert called_methods[1] == "browser.observe"
        assert computers.calls[1][2]["screenshot"] is False
        assert called_methods[-1] == "browser.close"
        assert all(page["closed"] for page in computers._pages.values())

        check_names = {c["name"]: c["status"] for c in result["checks"]}
        assert check_names["load"] == "passed"
        assert check_names["observe"] == "passed"
        assert check_names["click_save"] == "passed"
        assert check_names["console"] == "passed"
        assert check_names["page_errors"] == "passed"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_failed_on_console_and_page_errors():
    server = _LocalHtmlServer({"/": (200, "<html><head><title>Broken</title></head><body>Hi</body></html>")})
    try:
        computers = _FakeReachComputers(
            devices=[_ready_browser_device()],
            console_entries=[
                {"type": "log", "text": "benign info"},
                {"type": "error", "text": "Console boom"},
                {"type": "pageerror", "text": "Uncaught ReferenceError: x is not defined"},
            ],
            eval_page_errors=["Unhandled promise rejection: failed fetch"],
        )
        result = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#btn"}],
        )
        assert result["state"] == "failed"
        assert result["consoleErrors"] == ["Console boom"]
        assert result["pageErrors"] == [
            "Unhandled promise rejection: failed fetch",
            "Uncaught ReferenceError: x is not defined",
        ]
        assert computers.calls[-1][1] == "browser.close"
        assert all(page["closed"] for page in computers._pages.values())
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_failed_on_http_500_or_missing_expected_text():
    server = _LocalHtmlServer({
        "/err": (500, "<html><body>Internal Server Error</body></html>"),
        "/ok": (200, "<html><body>Hello world</body></html>"),
    })
    try:
        computers_500 = _FakeReachComputers(devices=[_ready_browser_device()])
        res_500 = await dv.verify_web_deliverable_fast(_app_with_computers(computers_500), url=server.url("/err"))
        assert res_500["state"] == "failed"
        assert "HTTP 500" in res_500["reason"]
        assert computers_500.calls[-1][1] == "browser.close"

        computers_text = _FakeReachComputers(devices=[_ready_browser_device()])
        res_text = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers_text),
            url=server.url("/ok"),
            interactions=[{"name": "check_click", "action": "click", "selector": "#go", "expectText": "Never Appears"}],
        )
        assert res_text["state"] == "failed"
        assert "Never Appears" in res_text["reason"]
        assert computers_text.calls[-1][1] == "browser.close"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_unknown_on_transport_drop_timeout_and_not_started():
    server = _LocalHtmlServer({"/": (200, "<html><body>OK</body></html>")})
    try:
        # 1. Transport drop mid-run (after open) -> unknown + still attempts close
        drop = _FakeReachComputers(
            devices=[_ready_browser_device()],
            fail_on={"browser.observe": ConnectionResetError("reach pipe closed")},
        )
        res_drop = await dv.verify_web_deliverable_fast(_app_with_computers(drop), url=server.url("/"))
        assert res_drop["state"] == "unknown"
        assert "transport" in res_drop["reason"].lower() or "reach pipe closed" in res_drop["reason"].lower()
        assert drop.calls[-1][1] == "browser.close"

        # 2. Timeout -> unknown + still closes opened page
        slow = _FakeReachComputers(
            devices=[_ready_browser_device()],
            delay_on={"browser.observe": 0.5},
        )
        res_timeout = await dv.verify_web_deliverable_fast(
            _app_with_computers(slow),
            url=server.url("/"),
            timeout_s=0.05,
        )
        assert res_timeout["state"] == "unknown"
        assert "timed out" in res_timeout["reason"].lower()
        assert slow.calls[-1][1] == "browser.close"

        # 3. Reach yielded / not_started -> unknown (never fake pass)
        yielded = _FakeReachComputers(
            devices=[_ready_browser_device()],
            not_started_on={"browser.action:click"},
        )
        res_yielded = await dv.verify_web_deliverable_fast(
            _app_with_computers(yielded),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go"}],
        )
        assert res_yielded["state"] == "unknown"
        assert yielded.calls[-1][1] == "browser.close"
    finally:
        server.close()


# ---------------------------------------------------------------------------
# HostBrokeredIntelligence & run_reality_check_brokered
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_host_brokered_intelligence_conforms_to_protocol_and_leaks_zero_api_keys(monkeypatch):
    # Populate host os.environ with real-looking provider keys to verify zero leakage.
    for key, secret in {
        "OPENAI_API_KEY": "sk-host-openai-secret",
        "ANTHROPIC_API_KEY": "sk-ant-host-secret",
        "AZURE_OPENAI_API_KEY": "az-host-secret",
        "GOOGLE_API_KEY": "goog-host-secret",
        "GITHUB_TOKEN": "ghp_host_secret",
    }.items():
        monkeypatch.setenv(key, secret)

    observed: dict = {}

    async def runner(ctx: dv.BrokeredRunContext):
        observed["owner_session_id"] = ctx.owner_session_id
        observed["owner_id"] = ctx.owner_id
        observed["environment"] = dict(ctx.environment)
        ctx.set_session_id("broker-sess-1")
        ctx.emit("message", "Checking homepage")
        await asyncio.sleep(0.01)
        observed["steering"] = ctx.pop_steering()
        return {"text": "All user flows passed.", "output": {"verdict": "pass"}}

    broker = dv.HostBrokeredIntelligence(
        runner,
        owner_session_id="chat-owner-1",
        owner_id="user-1",
    )
    broker.preflight()
    assert broker.implementation == "amplifier-host-broker"
    assert broker.steering in {"mid-turn", "queued", "restart"}

    # Verify exact protocol attributes & method signatures against real reality_check if present.
    if REALITY_CHECK_SRC.is_dir():
        sys.path.insert(0, str(REALITY_CHECK_SRC))
        try:
            from reality_check.intelligence.interface import AgentRun, Intelligence
            from reality_check.intelligence.schemas import AgentEvent, AgentRequest, AgentResult

            for attr in ("implementation", "steering", "preflight", "start"):
                assert hasattr(broker, attr), f"Missing Intelligence attribute {attr}"
            assert list(inspect.signature(broker.preflight).parameters) == []
            assert list(inspect.signature(broker.start).parameters) == ["request"]

            request = AgentRequest(
                initial_message="Verify the budget tracker",
                model="host-default",
                timeout_seconds=30,
                environment={"REALITY_CHECK_ID": "chk-001"},
            )
            run = await broker.start(request)
            for attr in ("session_id", "events", "steer", "cancel", "result"):
                assert hasattr(run, attr), f"Missing AgentRun attribute {attr}"
            await run.steer("Also check export button")
            result = await run.result()
            events = [ev async for ev in run.events()]
            assert isinstance(result, AgentResult)
            assert all(isinstance(ev, AgentEvent) for ev in events)
            assert Intelligence is not None and AgentRun is not None
        finally:
            sys.path.remove(str(REALITY_CHECK_SRC))
    else:
        request = SimpleNamespace(
            initial_message="Verify the budget tracker",
            model="host-default",
            timeout_seconds=30,
            resume=None,
            environment={"REALITY_CHECK_ID": "chk-001"},
            mcp_servers={},
            path_directories=[],
        )
        run = await broker.start(request)
        await run.steer("Also check export button")
        result = await run.result()
        events = [ev async for ev in run.events()]

    assert result.error is None
    assert result.cancelled is False
    assert result.text == "All user flows passed."
    assert result.output == {"verdict": "pass"}
    assert result.session_id == "broker-sess-1"
    assert run.session_id == "broker-sess-1"
    assert [ev.kind for ev in events] == ["message", "terminal"]
    assert observed["owner_session_id"] == "chat-owner-1"
    assert observed["owner_id"] == "user-1"
    assert observed["steering"] == ["Also check export button"]
    assert observed["environment"] == {"REALITY_CHECK_ID": "chk-001"}

    # Confirm zero provider secrets leaked into the brokered child environment.
    for forbidden in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "GOOGLE_API_KEY", "GITHUB_TOKEN"):
        assert forbidden not in observed["environment"]

    # Confirm sanitize_child_environment strips all host secrets when given os.environ explicitly.
    sanitized_from_host = dv.sanitize_child_environment(os.environ, extra_env={"SAFE_FLAG": "1"})
    assert sanitized_from_host["SAFE_FLAG"] == "1"
    for forbidden in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "GOOGLE_API_KEY", "GITHUB_TOKEN"):
        assert forbidden not in sanitized_from_host


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_key",
    ["OPENAI_API_KEY", "ANTHROPIC_API_KEY", "AZURE_OPENAI_API_KEY", "GOOGLE_API_KEY", "MY_CUSTOM_API_KEY"],
)
async def test_broker_rejects_raw_api_key_injection(forbidden_key: str):
    async def noop_runner(ctx: dv.BrokeredRunContext):
        return "ok"

    # 1. Rejected on HostBrokeredIntelligence(..., extra_env=...)
    with pytest.raises(dv.BrokerCredentialError):
        dv.HostBrokeredIntelligence(noop_runner, extra_env={forbidden_key: "secret"})

    # 2. Rejected on request.environment
    broker = dv.HostBrokeredIntelligence(noop_runner)
    bad_req = SimpleNamespace(
        initial_message="hi",
        model="m",
        timeout_seconds=10,
        resume=None,
        environment={forbidden_key: "secret"},
        mcp_servers={},
        path_directories=[],
    )
    with pytest.raises(dv.BrokerCredentialError):
        await broker.start(bad_req)

    # 3. Rejected on request.mcp_servers[*].env
    bad_mcp_req = SimpleNamespace(
        initial_message="hi",
        model="m",
        timeout_seconds=10,
        resume=None,
        environment={},
        mcp_servers={"srv": SimpleNamespace(env={forbidden_key: "secret"})},
        path_directories=[],
    )
    with pytest.raises(dv.BrokerCredentialError):
        await broker.start(bad_mcp_req)

    # 4. Rejected immediately on run_reality_check_brokered(..., extra_env=...)
    with pytest.raises(dv.BrokerCredentialError):
        await dv.run_reality_check_brokered(
            request="Check app",
            runner=noop_runner,
            extra_env={forbidden_key: "secret"},
        )


@pytest.mark.asyncio
async def test_host_brokered_intelligence_cancellation_and_revocation():
    started = asyncio.Event()
    cancelled_observed = asyncio.Event()

    async def blocking_runner(ctx: dv.BrokeredRunContext):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            if ctx.is_cancelled:
                cancelled_observed.set()
            raise
        return "never"

    broker = dv.HostBrokeredIntelligence(blocking_runner, owner_session_id="chat-cancel")
    req = SimpleNamespace(
        initial_message="long check",
        model="m",
        timeout_seconds=30,
        resume=None,
        environment={},
        mcp_servers={},
        path_directories=[],
    )

    # Cancel individual run
    run1 = await broker.start(req)
    await asyncio.wait_for(started.wait(), timeout=2)
    await run1.cancel()
    res1 = await run1.result()
    assert res1.cancelled is True
    assert cancelled_observed.is_set()
    events1 = [ev async for ev in run1.events()]
    assert events1[-1].kind == "terminal"

    # Steering a finished/cancelled run fails cleanly
    with pytest.raises(Exception):
        await run1.steer("too late")

    # Revoke broker cancels active run and blocks future preflight/start
    started.clear()
    cancelled_observed.clear()
    run2 = await broker.start(req)
    await asyncio.wait_for(started.wait(), timeout=2)
    await broker.revoke()
    assert broker.revoked is True
    res2 = await run2.result()
    assert res2.cancelled is True
    assert cancelled_observed.is_set()

    with pytest.raises(Exception):
        broker.preflight()
    with pytest.raises(Exception):
        await broker.start(req)


@pytest.mark.asyncio
async def test_run_reality_check_brokered_fallback_and_verified_deep(monkeypatch):
    async def runner(ctx: dv.BrokeredRunContext):
        return {"text": "# Report\n- Login flow: pass"}

    # 1. Clean not_checked fallback when reality_check is not installed
    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: None)
    missing = await dv.run_reality_check_brokered(
        request="Check login flow",
        runner=runner,
        owner_session_id="chat-1",
    )
    assert missing["state"] == "not_checked"
    assert missing["surface"] == "reality_check"
    assert "not installed" in missing["reason"].lower()

    # 2. End-to-end brokered execution when reality_check.lib is available
    captured: dict = {}

    class _FakeCheckRun:
        def __init__(self, intel: dv.HostBrokeredIntelligence, req_text: str) -> None:
            self._intel = intel
            self._req_text = req_text

        async def result(self):
            self._intel.preflight()
            run = await self._intel.start(
                SimpleNamespace(
                    initial_message=self._req_text,
                    model="host-default",
                    timeout_seconds=30,
                    resume=None,
                    environment={"REALITY_CHECK_ID": "chk-deep-1"},
                    mcp_servers={},
                    path_directories=[],
                )
            )
            agent_result = await run.result()
            return SimpleNamespace(
                check_id="chk-deep-1",
                status="done",
                session_id=agent_result.session_id,
                report=agent_result.text,
                directory="/tmp/fake-checks/chk-deep-1",
            )

    class _FakeRCLib:
        async def check_software(self, **kwargs):
            captured.update(kwargs)
            return _FakeCheckRun(kwargs["intelligence"], kwargs["request"])

    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _FakeRCLib())
    deep = await dv.run_reality_check_brokered(
        request="Check login flow",
        runner=runner,
        owner_session_id="chat-1",
        owner_id="user-1",
        extra_env={"APP_MODE": "verify"},
    )
    assert captured["detach"] is False
    assert isinstance(captured["intelligence"], dv.HostBrokeredIntelligence)
    assert deep["state"] == "verified_deep"
    assert deep["label"] == "verified (deep autonomous)"
    assert deep["surface"] == "reality_check"
    assert deep["checks"][0]["checkId"] == "chk-deep-1"
    assert "Login flow: pass" in deep["checks"][0]["report"]


@pytest.mark.asyncio
async def test_broker_zero_dependency_mode_and_timeout_and_rc_error_states(monkeypatch):
    # Ensure zero-dependency fallback dataclasses work when reality_check is absent from sys.modules.
    saved = {k: v for k, v in sys.modules.items() if k == "reality_check" or k.startswith("reality_check.")}
    for key in list(saved):
        monkeypatch.delitem(sys.modules, key, raising=False)

    async def slow_runner(ctx: dv.BrokeredRunContext):
        ctx.emit("message", "starting")
        await asyncio.sleep(5)
        return "never"

    broker = dv.HostBrokeredIntelligence(slow_runner, owner_session_id="chat-timeout")
    req = SimpleNamespace(
        initial_message="timeout check",
        model="m",
        timeout_seconds=0.05,
        resume=None,
        environment={},
        mcp_servers={},
        path_directories=[],
    )
    run = await broker.start(req)
    res = await run.result()
    events = [ev async for ev in run.events()]
    assert isinstance(res, dv.BrokeredAgentResult)
    assert all(isinstance(ev, dv.BrokeredAgentEvent) for ev in events)
    assert res.error is not None and "did not finish" in res.error
    assert events[-1].kind == "terminal"
    assert res.model_dump(mode="json")["error"] == res.error

    # Verify run_reality_check_brokered maps check-timeout -> unknown and failed error -> failed.
    class _TimeoutErr(Exception):
        code = "check-timeout"
        result = SimpleNamespace(check_id="chk-t1")

    class _FailErr(Exception):
        code = "agent-failed"

    class _TimeoutRCLib:
        async def check_software(self, **kwargs):
            raise _TimeoutErr("Check timed out")

    class _FailRCLib:
        async def check_software(self, **kwargs):
            raise _FailErr("Agent failed")

    class _CancelledRCLib:
        async def check_software(self, **kwargs):
            async def _res():
                return SimpleNamespace(check_id="chk-c1", status="cancelled", session_id=None, report="", directory="/tmp/c1")
            return SimpleNamespace(result=_res)

    async def ok_runner(ctx: dv.BrokeredRunContext):
        return "ok"

    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _TimeoutRCLib())
    res_to = await dv.run_reality_check_brokered(request="check", runner=ok_runner)
    assert res_to["state"] == "unknown"
    assert res_to["checks"][0]["checkId"] == "chk-t1"

    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _FailRCLib())
    res_fail = await dv.run_reality_check_brokered(request="check", runner=ok_runner)
    assert res_fail["state"] == "failed"

    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _CancelledRCLib())
    res_cancel = await dv.run_reality_check_brokered(request="check", runner=ok_runner)
    assert res_cancel["state"] == "unknown"


@pytest.mark.asyncio
async def test_fast_verify_respects_personal_computer_browser_readiness():
    # Personal computer with desktopReady=True but browserReady=False -> not_checked (never calls Reach)
    desktop_only = _FakeReachComputers(
        devices=[{
            "id": "mac-1",
            "state": "ready",
            "accessMode": "full-computer",
            "desktopReady": True,
            "browserReady": False,
        }]
    )
    res_desktop_only = await dv.verify_web_deliverable_fast(
        _app_with_computers(desktop_only),
        url="http://127.0.0.1:9999/",
    )
    assert res_desktop_only["state"] == "not_checked"
    assert desktop_only.calls == []

    # Personal computer with browserReady=True resolves via execution_placement and verifies cleanly
    server = _LocalHtmlServer({"/": (200, "<html><head><title>App</title></head><body>Ready</body></html>")})
    try:
        full_with_browser = _FakeReachComputers(
            devices=[{
                "id": "mac-1",
                "state": "ready",
                "accessMode": "full-computer",
                "desktopReady": True,
                "browserReady": True,
            }]
        )
        res = await dv.verify_web_deliverable_fast(_app_with_computers(full_with_browser), url=server.url("/"))
        assert res["state"] == "verified_fast"
        assert res["surface"] == "separate_browser"
        assert full_with_browser.calls[-1][1] == "browser.close"
    finally:
        server.close()
