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
        status_override_on: dict[str, str | None] | None = None,
        pageerror_captured: bool | None = True,
        errors_dropped: object = 0,
        console_truncated: bool | None = None,
        stop_generation: int = 2,
        omit_observe_work: bool = False,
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
        self._status_override_on = dict(status_override_on or {})
        self._pageerror_captured = pageerror_captured
        self._errors_dropped = errors_dropped
        self._console_truncated = console_truncated
        self._stop_generation = stop_generation
        self._omit_observe_work = omit_observe_work
        self._mcp_envelope = mcp_envelope
        self.calls: list[tuple[str, str, dict]] = []
        self._pages: dict[str, dict] = {}
        self._seq = 0
        self._expected_work: dict | None = None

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
            if key in self._status_override_on:
                override = self._status_override_on[key]
                body: dict = {"target": params.get("target"), "action": params.get("action"), "result": []}
                if override is not None:
                    body["status"] = override
                return self._wrap({
                    "request_id": "req-override",
                    "device_id": identity,
                    "result": body,
                })

        if method == "browser.open":
            url = params["url"]
            http_status = 200
            html = ""
            page_console: list[dict] = []
            try:
                with urlopen(url, timeout=3) as resp:
                    http_status = resp.status
                    html = resp.read().decode("utf-8", errors="replace")
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, int):
                    http_status = code
                    html = exc.read().decode("utf-8", errors="replace") if hasattr(exc, "read") else ""
                    page_console.append({
                        "type": "error",
                        "text": f"Failed to load resource: the server responded with a status of {code}",
                        "url": url,
                    })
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
                "console": page_console,
                "closed": False,
                "http_status_internal": http_status,
            }
            # Real Reach browser.open does NOT return http_status.
            return self._wrap({
                "request_id": f"req-open-{self._seq}",
                "device_id": identity,
                "result": {
                    "status": "completed",
                    "target": target,
                    "route": "browser_protocol",
                },
            })

        if method == "browser.observe":
            page = self._pages[params["target"]["id"]]
            self._expected_work = {"incarnation": "inc-1", "generations": {"stop": self._stop_generation}}
            obs_payload: dict = {
                "status": "completed",
                "target": page["target"],
                "route": "browser_protocol",
                "title": page["title"],
                "text": page["text"],
            }
            if not self._omit_observe_work:
                obs_payload["work"] = dict(self._expected_work)
            return self._wrap(obs_payload)

        if method == "browser.action":
            # Enforce Reach work-token fencing whenever stop_generation > 0.
            if self._stop_generation > 0:
                supplied_work = params.get("work")
                if not supplied_work or supplied_work != self._expected_work:
                    return self._wrap({
                        "request_id": "req-fenced",
                        "device_id": identity,
                        "result": {
                            "status": "not_started",
                            "code": "reobserve_required",
                            "message": "Stop generation is non-zero; pass the work token from browser.observe.",
                        },
                    })

            page = self._pages[params["target"]["id"]]
            action = params["action"]
            action_params = params.get("params") or {}
            extra_result_fields: dict = {}
            if action == "console":
                val = list(page["console"]) + list(self._console_entries)
                if self._pageerror_captured is not None:
                    extra_result_fields["pageerror_captured"] = self._pageerror_captured
                if self._errors_dropped is not None:
                    extra_result_fields["errors_dropped"] = self._errors_dropped
                if self._console_truncated is not None:
                    extra_result_fields["truncated"] = self._console_truncated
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
                    **extra_result_fields,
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


def _ready_browser_device(device_id: str = "local-browser", *, reach_local: bool = True) -> dict:
    return {
        "id": device_id,
        "state": "ready",
        "accessMode": "browser-only",
        "browserReady": True,
        "desktopReady": False,
        "reachLocal": reach_local,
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
async def test_fast_verify_not_checked_when_interactions_missing_empty_or_no_postcondition():
    server = _LocalHtmlServer({"/" : (200, "<html><head><title>App</title></head><body><button id='go'>Go</button></body></html>")})
    try:
        # Case 1: interactions=None -> still loads page and inspects console/pageerror, then returns not_checked
        c_none = _FakeReachComputers(devices=[_ready_browser_device()])
        res_none = await dv.verify_web_deliverable_fast(_app_with_computers(c_none), url=server.url("/"))
        assert res_none["state"] == "not_checked"
        assert res_none["reason"] == (
            "Page loaded without errors, but no primary-control interaction was supplied to certify fast verification."
        )
        assert [m for _, m, _ in c_none.calls] == [
            "browser.open",
            "browser.observe",
            "browser.action",
            "browser.close",
        ]
        assert c_none.calls[2][2]["action"] == "console"
        assert all(page["closed"] for page in c_none._pages.values())

        # Case 2: interactions=[] -> still loads page and inspects console/pageerror, then returns not_checked
        c_empty = _FakeReachComputers(devices=[_ready_browser_device()])
        res_empty = await dv.verify_web_deliverable_fast(_app_with_computers(c_empty), url=server.url("/"), interactions=[])
        assert res_empty["state"] == "not_checked"
        assert res_empty["reason"] == (
            "Page loaded without errors, but no primary-control interaction was supplied to certify fast verification."
        )
        assert [m for _, m, _ in c_empty.calls] == [
            "browser.open",
            "browser.observe",
            "browser.action",
            "browser.close",
        ]
        assert all(page["closed"] for page in c_empty._pages.values())

        # Case 3: click without observable postcondition (expectSelector/expectText/query) -> not_checked
        c_no_post = _FakeReachComputers(devices=[_ready_browser_device()])
        res_no_post = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_no_post),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go"}],
        )
        assert res_no_post["state"] == "not_checked"
        assert "postcondition" in res_no_post["reason"].lower()
        assert c_no_post.calls[-1][1] == "browser.close"

        # Case 4: wait-only without control interaction -> not_checked
        c_wait = _FakeReachComputers(devices=[_ready_browser_device()])
        res_wait = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_wait),
            url=server.url("/"),
            interactions=[{"action": "wait", "timeout_ms": 10}],
        )
        assert res_wait["state"] == "not_checked"
        assert c_wait.calls[-1][1] == "browser.close"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_detects_load_errors_even_without_interactions():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>Crashy App</title></head><body>Hi</body></html>"),
        "/err": (500, "<html><body>Server boom</body></html>"),
    })
    try:
        # Uncaught JS pageerror on load with interactions=None -> failed (NEVER hidden behind not_checked)
        c_none = _FakeReachComputers(
            devices=[_ready_browser_device()],
            console_entries=[{"type": "pageerror", "text": "ReferenceError: boot is not defined"}],
        )
        res_none = await dv.verify_web_deliverable_fast(_app_with_computers(c_none), url=server.url("/"))
        assert res_none["state"] == "failed"
        assert res_none["pageErrors"] == ["ReferenceError: boot is not defined"]
        assert c_none.calls[-1][1] == "browser.close"

        # Uncaught JS pageerror on load with interactions=[] -> failed
        c_empty = _FakeReachComputers(
            devices=[_ready_browser_device()],
            console_entries=[{"type": "pageerror", "text": "TypeError: Cannot read properties of null"}],
        )
        res_empty = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_empty),
            url=server.url("/"),
            interactions=[],
        )
        assert res_empty["state"] == "failed"
        assert res_empty["pageErrors"] == ["TypeError: Cannot read properties of null"]
        assert c_empty.calls[-1][1] == "browser.close"

        # HTTP 500 load console error with interactions=[] -> failed
        c_500 = _FakeReachComputers(devices=[_ready_browser_device()])
        res_500 = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_500),
            url=server.url("/err"),
            interactions=[],
        )
        assert res_500["state"] == "failed"
        assert any("500" in err for err in res_500["consoleErrors"])
        assert c_500.calls[-1][1] == "browser.close"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_requires_explicit_non_negative_int_errors_dropped():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>App</title></head><body><button id='go'>Save</button></body></html>")
    })
    try:
        # Missing or non-int/bool/negative errors_dropped alongside pageerror_captured=True -> unknown
        for bad_dropped in (None, False, True, -1, "0"):
            c_bad = _FakeReachComputers(
                devices=[_ready_browser_device()],
                click_updates_text="Saved!",
                pageerror_captured=True,
                errors_dropped=bad_dropped,
            )
            res_bad = await dv.verify_web_deliverable_fast(
                _app_with_computers(c_bad),
                url=server.url("/"),
                interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
            )
            assert res_bad["state"] == "unknown", f"Expected unknown for errors_dropped={bad_dropped!r}"
            assert "errors_dropped" in res_bad["reason"]
            assert any(c["name"] == "error_telemetry_complete" and c["status"] == "unknown" for c in res_bad["checks"])
            assert c_bad.calls[-1][1] == "browser.close"

        # Missing errors_dropped WITH a concrete pageerror still reports failed (never hides crash)
        c_fail = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            pageerror_captured=True,
            errors_dropped=None,
            console_entries=[{"type": "pageerror", "text": "Uncaught Error: init crash"}],
        )
        res_fail = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_fail),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_fail["state"] == "failed"
        assert res_fail["pageErrors"] == ["Uncaught Error: init crash"]
        assert c_fail.calls[-1][1] == "browser.close"
    finally:
        server.close()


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
            stop_generation=3,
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

        # Every browser.action call (including eval, click, query, and console) MUST carry the work token.
        action_calls = [params for _, method, params in computers.calls if method == "browser.action"]
        assert action_calls, "Expected browser.action calls"
        assert any(call.get("action") == "console" for call in action_calls)
        for call in action_calls:
            assert call.get("work") == {"incarnation": "inc-1", "generations": {"stop": 3}}, (
                f"Missing or mismatched work token on browser.action({call.get('action')})"
            )

        check_names = {c["name"]: c["status"] for c in result["checks"]}
        assert check_names["load"] == "passed"
        assert check_names["observe"] == "passed"
        assert check_names["click_save"] == "passed"
        assert check_names["console"] == "passed"
        assert check_names["page_errors"] == "passed"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_unknown_when_pageerror_capture_unavailable():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>App</title></head><body><button id='go'>Save</button></body></html>")
    })
    try:
        # Case 1: Reach console omits pageerror_captured (older helper) -> unknown (never verified_fast)
        c_omitted = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            pageerror_captured=None,
        )
        res_omitted = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_omitted),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_omitted["state"] == "unknown"
        assert "Uncaught page-error capture is unavailable on this browser helper" in res_omitted["reason"]
        page_err_check = next(c for c in res_omitted["checks"] if c["name"] == "page_errors")
        assert page_err_check["status"] == "unknown"
        assert c_omitted.calls[-1][1] == "browser.close"

        # Case 2: pageerror_captured=False -> unknown even if eval succeeded after load
        c_false = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            pageerror_captured=False,
        )
        res_false = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_false),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_false["state"] == "unknown"
        assert "Uncaught page-error capture is unavailable on this browser helper" in res_false["reason"]
        assert c_false.calls[-1][1] == "browser.close"

        # Case 3: pageerror_captured=False with an observed console error still fails honestly
        c_fail = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            pageerror_captured=False,
            console_entries=[{"type": "error", "text": "App init failed", "url": server.url("/app.js")}],
        )
        res_fail = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_fail),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_fail["state"] == "failed"
        assert res_fail["consoleErrors"] == ["App init failed"]
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_unknown_when_error_telemetry_truncated_and_failed_when_surviving_error():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>App</title></head><body><button id='go'>Save</button></body></html>")
    })
    try:
        noisy_logs = [{"type": "log", "text": f"heartbeat {idx}"} for idx in range(100)]

        # Case 1: Initial load-time pageerror evicted by 100 console.log entries -> unknown (NEVER verified_fast)
        c_dropped = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=noisy_logs,
            pageerror_captured=True,
            errors_dropped=1,
        )
        res_dropped = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_dropped),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_dropped["state"] == "unknown"
        assert res_dropped["state"] != "verified_fast"
        assert (
            "Browser error telemetry was truncated (errors_dropped=1); verification coverage is incomplete."
            in res_dropped["reason"]
        )
        telemetry_check = next(c for c in res_dropped["checks"] if c["name"] == "error_telemetry_complete")
        assert telemetry_check["status"] == "unknown"
        assert telemetry_check["errorsDropped"] == 1
        assert c_dropped.calls[-1][1] == "browser.close"

        # Case 2: truncated=True flag alone (without errors_dropped) -> unknown (NEVER verified_fast)
        c_trunc = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=noisy_logs,
            pageerror_captured=True,
            console_truncated=True,
        )
        res_trunc = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_trunc),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_trunc["state"] == "unknown"
        assert (
            "Browser error telemetry was truncated (errors_dropped=0); verification coverage is incomplete."
            in res_trunc["reason"]
        )
        assert any(c["name"] == "error_telemetry_complete" and c["status"] == "unknown" for c in res_trunc["checks"])
        assert c_trunc.calls[-1][1] == "browser.close"

        # Case 3: errors_dropped=1 WITH a surviving console.error -> still fails honestly
        c_surviving_fail = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=[
                *noisy_logs[:99],
                {"type": "error", "text": "Uncaught TypeError: submit failed", "url": server.url("/app.js")},
            ],
            pageerror_captured=True,
            errors_dropped=1,
        )
        res_surviving_fail = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_surviving_fail),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_surviving_fail["state"] == "failed"
        assert res_surviving_fail["consoleErrors"] == ["Uncaught TypeError: submit failed"]
        assert any(
            c["name"] == "error_telemetry_complete" and c["errorsDropped"] == 1
            for c in res_surviving_fail["checks"]
        )
        assert c_surviving_fail.calls[-1][1] == "browser.close"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_favicon_404_ignored_while_real_console_errors_fail():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>App</title></head><body><button id='go'>Save</button></body></html>")
    })
    try:
        # 1. Implicit /favicon.ico 404 is ignored -> verified_fast
        c_fav = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=[
                {
                    "type": "error",
                    "text": "Failed to load resource: the server responded with a status of 404 (Not Found)",
                    "url": server.url("/favicon.ico"),
                }
            ],
        )
        res_fav = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_fav),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_fav["state"] == "verified_fast"
        assert res_fav["consoleErrors"] == []

        # 2. /favicon.ico 404 + real app 404 -> failed with only the real app error
        c_mixed = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=[
                {
                    "type": "error",
                    "text": "Failed to load resource: the server responded with a status of 404 (Not Found)",
                    "url": server.url("/favicon.ico"),
                },
                {
                    "type": "error",
                    "text": "Failed to load resource: the server responded with a status of 404 (Not Found)",
                    "url": server.url("/api/items"),
                },
            ],
        )
        res_mixed = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_mixed),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_mixed["state"] == "failed"
        assert len(res_mixed["consoleErrors"]) == 1

        # 3. 404 error WITHOUT a URL must NEVER be swallowed -> failed
        c_no_url = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=[
                {
                    "type": "error",
                    "text": "Failed to load resource: the server responded with a status of 404 (Not Found)",
                }
            ],
        )
        res_no_url = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_no_url),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_no_url["state"] == "failed"
        assert len(res_no_url["consoleErrors"]) == 1

        # 4. Non-404 error on /favicon.ico URL must NOT be swallowed -> failed
        c_other = _FakeReachComputers(
            devices=[_ready_browser_device()],
            click_updates_text="Saved!",
            console_entries=[
                {
                    "type": "error",
                    "text": "Uncaught TypeError: unexpected favicon failure",
                    "url": server.url("/favicon.ico"),
                }
            ],
        )
        res_other = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_other),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
        )
        assert res_other["state"] == "failed"
        assert res_other["consoleErrors"] == ["Uncaught TypeError: unexpected favicon failure"]
    finally:
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_work_token_fencing_and_non_completed_action_status():
    server = _LocalHtmlServer({"/": (200, "<html><body><button id='go'>Save</button></body></html>")})
    try:
        # 1. Non-zero stop generation where observe omits work -> fake enforces fencing and rejects -> unknown
        c_unfenced = _FakeReachComputers(
            devices=[_ready_browser_device()],
            stop_generation=4,
            omit_observe_work=True,
        )
        res_unfenced = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_unfenced),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Save"}],
        )
        assert res_unfenced["state"] == "unknown"
        assert "work token" in res_unfenced["reason"].lower() or "reobserve" in res_unfenced["reason"].lower()
        assert c_unfenced.calls[-1][1] == "browser.close"

        # 2. browser.action(console) returning yielded or missing status -> unknown (never verified_fast)
        for bad_status in ("not_started", "yielded", None):
            c_console = _FakeReachComputers(
                devices=[_ready_browser_device()],
                click_updates_text="Saved!",
                status_override_on={"browser.action:console": bad_status},
            )
            res_console = await dv.verify_web_deliverable_fast(
                _app_with_computers(c_console),
                url=server.url("/"),
                interactions=[{"action": "click", "selector": "#go", "expectText": "Saved!"}],
            )
            assert res_console["state"] == "unknown", f"Expected unknown for console status={bad_status!r}"
            assert c_console.calls[-1][1] == "browser.close"

        # 3. browser.action(query) returning yielded -> unknown
        c_query = _FakeReachComputers(
            devices=[_ready_browser_device()],
            status_override_on={"browser.action:query": "yielded"},
        )
        res_query = await dv.verify_web_deliverable_fast(
            _app_with_computers(c_query),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectSelector": "#go"}],
        )
        assert res_query["state"] == "unknown"
        assert c_query.calls[-1][1] == "browser.close"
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
        res_500 = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers_500),
            url=server.url("/err"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Internal Server Error"}],
        )
        assert res_500["state"] == "failed"
        assert any("500" in err for err in res_500["consoleErrors"])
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
    sample_step = [{"action": "click", "selector": "#go", "expectText": "OK"}]
    try:
        # 1. Transport drop mid-run (after open) -> unknown + still attempts close
        drop = _FakeReachComputers(
            devices=[_ready_browser_device()],
            fail_on={"browser.observe": ConnectionResetError("reach pipe closed")},
        )
        res_drop = await dv.verify_web_deliverable_fast(
            _app_with_computers(drop),
            url=server.url("/"),
            interactions=sample_step,
        )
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
            interactions=sample_step,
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
            interactions=sample_step,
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
    # Populate host os.environ with real-looking provider keys and arbitrary vars to verify strict allowlist.
    ambient_secrets = {
        "OPENAI_API_KEY": "sk-host-openai-secret",
        "ANTHROPIC_API_KEY": "sk-ant-host-secret",
        "AZURE_OPENAI_API_KEY": "az-host-secret",
        "AZURE_OPENAI_KEY": "az-key-secret",
        "AWS_BEARER_TOKEN_BEDROCK": "aws-bedrock-bearer-secret",
        "HF_TOKEN": "hf_host_secret",
        "CLAUDE_CODE_OAUTH_TOKEN": "claude-oauth-secret",
        "GOOGLE_API_KEY": "goog-host-secret",
        "GITHUB_TOKEN": "ghp_host_secret",
        "UNLISTED_CUSTOM_SECRET": "unlisted-secret-value",
        "MY_RANDOM_APP_SETTING": "should-be-stripped-by-allowlist",
    }
    for key, secret in ambient_secrets.items():
        monkeypatch.setenv(key, secret)
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("LANG", "C.UTF-8")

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

    # Confirm zero ambient secrets leaked into the brokered child environment.
    for forbidden in ambient_secrets:
        assert forbidden not in observed["environment"]

    # Confirm sanitize_child_environment strips os.environ strictly to CHILD_ENV_ALLOWLIST + extra_env.
    sanitized_from_host = dv.sanitize_child_environment(os.environ, extra_env={"SAFE_FLAG": "1"})
    assert sanitized_from_host["SAFE_FLAG"] == "1"
    assert sanitized_from_host["NO_COLOR"] == "1"
    assert sanitized_from_host["LANG"] == "C.UTF-8"
    for key in sanitized_from_host:
        assert key == "SAFE_FLAG" or key.upper() in dv.CHILD_ENV_ALLOWLIST, f"Unexpected non-allowlisted key: {key}"
    for stripped in ambient_secrets:
        assert stripped not in sanitized_from_host


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_key",
    [
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_KEY",
        "AWS_BEARER_TOKEN_BEDROCK",
        "HF_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GOOGLE_API_KEY",
        "MY_CUSTOM_API_KEY",
        "CUSTOM_SERVICE_TOKEN",
        "CUSTOM_SERVICE_KEY",
    ],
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
    # Without a classifier, even status="done" MUST default to unknown (never verified_deep).
    unclassified = await dv.run_reality_check_brokered(
        request="Check login flow",
        runner=runner,
        owner_session_id="chat-1",
        owner_id="user-1",
        extra_env={"APP_MODE": "verify"},
    )
    assert captured["detach"] is False
    assert isinstance(captured["intelligence"], dv.HostBrokeredIntelligence)
    assert unclassified["state"] == "unknown"
    assert "Reality Check completed without a structured pass/fail verdict" in unclassified["reason"]
    assert unclassified["checks"][0]["checkId"] == "chk-deep-1"

    # With an explicit affirmative classifier ("verified_deep" or "passed"), status="done" -> verified_deep.
    for verdict in ("verified_deep", "passed"):
        deep = await dv.run_reality_check_brokered(
            request="Check login flow",
            runner=runner,
            owner_session_id="chat-1",
            owner_id="user-1",
            extra_env={"APP_MODE": "verify"},
            classify_report=lambda res, v=verdict: v if "Login flow: pass" in res.report else "failed",
        )
        assert deep["state"] == "verified_deep"
        assert deep["label"] == "verified (deep autonomous)"
        assert deep["surface"] == "reality_check"
        assert deep["checks"][0]["checkId"] == "chk-deep-1"
        assert "Login flow: pass" in deep["checks"][0]["report"]


@pytest.mark.asyncio
async def test_reality_check_completed_failure_report_and_non_done_cannot_be_overridden(monkeypatch):
    def _make_rc_lib(status: str, report: str):
        class _StaticRCLib:
            async def check_software(self, **kwargs):
                async def _res():
                    return SimpleNamespace(
                        check_id=f"chk-{status}",
                        status=status,
                        session_id="sess-rc",
                        report=report,
                        directory=f"/tmp/fake-checks/{status}",
                    )
                return SimpleNamespace(result=_res)
        return _StaticRCLib()

    async def noop_runner(ctx: dv.BrokeredRunContext):
        return "ok"

    # 1. Completed report stating the primary workflow failed:
    #    - without classifier -> unknown (NEVER verified_deep)
    #    - with classifier returning None -> unknown
    #    - with classifier inspecting report -> failed
    failing_report = "# Reality Check Report\n- Primary checkout workflow: FAILED (HTTP 500 on submit)"
    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _make_rc_lib("done", failing_report))

    res_no_cls = await dv.run_reality_check_brokered(request="Verify checkout", runner=noop_runner)
    assert res_no_cls["state"] == "unknown"
    assert "Reality Check completed without a structured pass/fail verdict" in res_no_cls["reason"]

    res_none_cls = await dv.run_reality_check_brokered(
        request="Verify checkout",
        runner=noop_runner,
        classify_report=lambda _r: None,
    )
    assert res_none_cls["state"] == "unknown"
    assert "Reality Check completed without a structured pass/fail verdict" in res_none_cls["reason"]

    res_with_cls = await dv.run_reality_check_brokered(
        request="Verify checkout",
        runner=noop_runner,
        classify_report=lambda r: "failed" if "FAILED" in r.report else "verified_deep",
    )
    assert res_with_cls["state"] == "failed"

    # 2. Completed with empty report cannot be certified verified_deep even with permissive classifier.
    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _make_rc_lib("done", "   "))
    res_empty_report = await dv.run_reality_check_brokered(
        request="Verify checkout",
        runner=noop_runner,
        classify_report=lambda _r: "verified_deep",
    )
    assert res_empty_report["state"] == "unknown"

    # 3. Cancelled / timed-out / error / interrupted / failed runs can NEVER be overridden into verified_deep.
    for bad_status, expected_state in (
        ("cancelled", "unknown"),
        ("timed-out", "unknown"),
        ("error", "unknown"),
        ("interrupted", "unknown"),
        ("failed", "failed"),
    ):
        monkeypatch.setattr(dv, "_import_reality_check_lib", lambda s=bad_status: _make_rc_lib(s, "Partial notes: looked ok"))
        for permissive in ("verified_deep", "passed"):
            res_non_done = await dv.run_reality_check_brokered(
                request="Verify checkout",
                runner=noop_runner,
                classify_report=lambda _r, p=permissive: p,
            )
            assert res_non_done["state"] == expected_state, (
                f"status={bad_status!r} with permissive classifier {permissive!r} returned {res_non_done['state']!r}"
            )
            assert res_non_done["state"] != "verified_deep"

    # 4. Cancelled run where classifier explicitly observes failure stays failed.
    monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _make_rc_lib("cancelled", "Crash observed before cancel"))
    res_cancel_fail = await dv.run_reality_check_brokered(
        request="Verify checkout",
        runner=noop_runner,
        classify_report=lambda _r: "failed",
    )
    assert res_cancel_fail["state"] == "failed"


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
            "reachLocal": True,
        }]
    )
    res_desktop_only = await dv.verify_web_deliverable_fast(
        _app_with_computers(desktop_only),
        url="http://127.0.0.1:9999/",
    )
    assert res_desktop_only["state"] == "not_checked"
    assert desktop_only.calls == []

    # Personal computer with browserReady=True resolves via execution_placement and verifies cleanly
    server = _LocalHtmlServer({"/": (200, "<html><head><title>App</title></head><body><button id='go'>Ready</button></body></html>")})
    try:
        full_with_browser = _FakeReachComputers(
            devices=[{
                "id": "mac-1",
                "state": "ready",
                "accessMode": "full-computer",
                "desktopReady": True,
                "browserReady": True,
                "reachLocal": True,
            }],
            click_updates_text="Done",
        )
        res = await dv.verify_web_deliverable_fast(
            _app_with_computers(full_with_browser),
            url=server.url("/"),
            interactions=[{"action": "click", "selector": "#go", "expectText": "Done"}],
        )
        assert res["state"] == "verified_fast"
        assert res["surface"] == "separate_browser"
        assert full_with_browser.calls[-1][1] == "browser.close"
    finally:
        server.close()


# ---------------------------------------------------------------------------
# Host action surface: verification.surfaces & verification.fast via AppService
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verification_actions_catalog_and_schema_validation(tmp_path):
    from amplifier_web.service import ACTION_DEFINITIONS, ACTION_POLICIES, AppService
    from amplifier_web.workspace_work_effects import SAFE_ACTIONS

    assert "verification.surfaces" in ACTION_DEFINITIONS
    assert "verification.fast" in ACTION_DEFINITIONS
    assert "verification.deep" in ACTION_DEFINITIONS
    assert ACTION_POLICIES["verification.surfaces"]["access"] == "peer_read"
    assert ACTION_POLICIES["verification.fast"]["access"] == "domain_authoritative"
    assert ACTION_POLICIES["verification.deep"]["access"] == "domain_authoritative"
    assert "verification.surfaces" in SAFE_ACTIONS
    assert "verification.fast" not in SAFE_ACTIONS
    assert "verification.deep" not in SAFE_ACTIONS

    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]

        # Discover via real app_bridge list_actions with prefix="verification."
        catalog = await app.app_bridge("list_actions", {"prefix": "verification."}, sid)
        assert catalog["nextOffset"] is None
        names = [item["name"] for item in catalog["items"]]
        assert names == ["verification.deep", "verification.fast", "verification.surfaces"]
        by_name = {item["name"]: item for item in catalog["items"]}

        surfaces_schema = by_name["verification.surfaces"]["inputSchema"]
        assert surfaces_schema["additionalProperties"] is False
        assert surfaces_schema["required"] == []

        fast_schema = by_name["verification.fast"]["inputSchema"]
        assert fast_schema["additionalProperties"] is False
        assert fast_schema["required"] == ["url"]
        assert fast_schema["properties"]["timeoutSeconds"] == {"type": "number", "minimum": 5.0, "maximum": 60.0}
        assert fast_schema["properties"]["interactions"]["maxItems"] == 20
        assert fast_schema["properties"]["interactions"]["items"]["additionalProperties"] is False
        assert fast_schema["properties"]["interactions"]["items"]["properties"]["params"]["additionalProperties"] is False

        deep_schema = by_name["verification.deep"]["inputSchema"]
        assert deep_schema["additionalProperties"] is False
        assert deep_schema["required"] == []
        assert deep_schema["properties"]["timeoutSeconds"] == {"type": "number", "minimum": 5.0, "maximum": 120.0}
        assert deep_schema["properties"]["criteria"]["maxItems"] == 10

        # Schema rejections via real AppService.dispatch
        for bad_args in (
            {"unexpected": True},
        ):
            with pytest.raises(AppError):
                await app.dispatch("verification.surfaces", bad_args, include_state=False)

        for bad_fast_args in (
            {},  # missing required url
            {"url": ""},  # empty url
            {"url": "http://127.0.0.1:8000/", "extraField": 1},  # additionalProperties: false
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": 4},  # below minimum 5
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": 61},  # above maximum 60
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": True},  # bool not number
            {"url": "http://127.0.0.1:8000/", "interactions": [{"action": "click", "selector": "#x"}] * 21},  # > 20
            {"url": "http://127.0.0.1:8000/", "interactions": [{"action": "eval", "selector": "#x"}]},  # disallowed action
            {"url": "http://127.0.0.1:8000/", "interactions": [{"action": "click", "bogus": 1}]},  # closed step schema
            {"url": "http://127.0.0.1:8000/", "interactions": [{"action": "click", "params": {"bogus": 1}}]},  # closed params
        ):
            with pytest.raises(AppError):
                await app.dispatch("verification.fast", bad_fast_args, include_state=False)

        for bad_deep_args in (
            {},  # missing both url and target
            {"url": "   "},  # blank url
            {"target": "   "},  # blank target
            {"url": "http://127.0.0.1:8000/", "extraField": 1},  # additionalProperties: false
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": 4},  # below minimum 5
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": 121},  # above maximum 120
            {"url": "http://127.0.0.1:8000/", "timeoutSeconds": True},  # bool not number
            {"url": "http://127.0.0.1:8000/", "criteria": ["ok"] * 11},  # > 10 criteria
            {"url": "http://127.0.0.1:8000/", "criteria": [""]},  # empty criterion
        ):
            with pytest.raises(AppError):
                await app.dispatch("verification.deep", bad_deep_args, include_state=False)
    finally:
        await app.close()


@pytest.mark.asyncio
async def test_verification_surfaces_and_fast_dispatch_end_to_end(tmp_path):
    from amplifier_web.service import AppService

    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>Dashboard</title></head><body><button id='go'>Save</button></body></html>"),
    })
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]
        await app.dispatch("session.create", {})
        other_sid = app.state["selectedSessionId"]

        # 1. Zero devices: verification.surfaces reports unavailable with zero side effects;
        #    verification.fast returns not_checked immediately.
        app.computers = _FakeReachComputers(devices=[])
        surf_empty = await app.dispatch("verification.surfaces", {}, include_state=False)
        assert surf_empty["accepted"] is True
        assert surf_empty["result"]["available"] == []
        assert surf_empty["result"]["surfaces"]["separate_browser"]["available"] is False
        assert app.computers.calls == []

        fast_no_browser = await app.app_bridge(
            "dispatch",
            {"action": "verification.fast", "args": {"url": server.url("/")}},
            sid,
        )
        assert fast_no_browser["accepted"] is True
        assert fast_no_browser["result"]["state"] == "not_checked"
        assert fast_no_browser["result"]["reason"] == "No ready browser is available on this computer."
        assert set(fast_no_browser["state"]) == {"revision", "sessionId", "_stateAccess"}
        assert app.computers.calls == []

        # 2. Ready browser + load-time pageerror with interactions=[] -> failed (via real dispatcher!)
        app.computers = _FakeReachComputers(
            devices=[_ready_browser_device("reach-local")],
            console_entries=[{"type": "pageerror", "text": "Uncaught ReferenceError: initApp is not defined"}],
        )
        surf_ready = await app.app_bridge(
            "dispatch",
            {"action": "verification.surfaces", "args": {}},
            sid,
        )
        assert surf_ready["accepted"] is True
        assert surf_ready["result"]["available"] == ["separate_browser"]
        assert surf_ready["result"]["surfaces"]["separate_browser"]["deviceId"] == "reach-local"
        assert app.computers.calls == []

        fast_load_crash = await app.dispatch(
            "verification.fast",
            {"url": server.url("/"), "interactions": [], "timeoutSeconds": 10},
            include_state=False,
        )
        assert fast_load_crash["accepted"] is True
        assert fast_load_crash["result"]["state"] == "failed"
        assert fast_load_crash["result"]["pageErrors"] == ["Uncaught ReferenceError: initApp is not defined"]
        assert app.computers.calls[-1][1] == "browser.close"

        # 3. Clean page + interactions=[] -> not_checked (loaded cleanly, no interaction to certify)
        app.computers = _FakeReachComputers(devices=[_ready_browser_device("reach-local")])
        fast_clean_empty = await app.dispatch(
            "verification.fast",
            {"url": server.url("/"), "interactions": []},
            include_state=False,
        )
        assert fast_clean_empty["accepted"] is True
        assert fast_clean_empty["result"]["state"] == "not_checked"
        assert fast_clean_empty["result"]["reason"] == (
            "Page loaded without errors, but no primary-control interaction was supplied to certify fast verification."
        )
        assert app.computers.calls[-1][1] == "browser.close"

        # 4. Missing errors_dropped key alongside pageerror_captured=True -> unknown
        app.computers = _FakeReachComputers(
            devices=[_ready_browser_device("reach-local")],
            click_updates_text="Saved!",
            pageerror_captured=True,
            errors_dropped=None,
        )
        fast_missing_dropped = await app.dispatch(
            "verification.fast",
            {
                "url": server.url("/"),
                "interactions": [{"name": "save", "action": "click", "selector": "#go", "expectText": "Saved!"}],
            },
            include_state=False,
        )
        assert fast_missing_dropped["accepted"] is True
        assert fast_missing_dropped["result"]["state"] == "unknown"
        assert "errors_dropped" in fast_missing_dropped["result"]["reason"]
        assert app.computers.calls[-1][1] == "browser.close"

        # 5. Complete Reach 0.6.10 telemetry (pageerror_captured=True, errors_dropped=0) + passing interaction -> verified_fast
        app.computers = _FakeReachComputers(
            devices=[_ready_browser_device("reach-local")],
            click_updates_text="Saved!",
            pageerror_captured=True,
            errors_dropped=0,
            stop_generation=5,
        )
        fast_pass = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.fast",
                "args": {
                    "url": server.url("/"),
                    "interactions": [
                        {
                            "name": "click_save",
                            "action": "click",
                            "selector": "#go",
                            "expectSelector": "#go",
                            "expectText": "Saved!",
                        }
                    ],
                    "timeoutSeconds": 15,
                },
            },
            sid,
        )
        assert fast_pass["accepted"] is True
        assert fast_pass["result"]["state"] == "verified_fast"
        assert fast_pass["result"]["label"] == "verified (fast deterministic)"
        assert fast_pass["result"]["surface"] == "separate_browser"
        assert fast_pass["result"]["consoleErrors"] == []
        assert fast_pass["result"]["pageErrors"] == []
        assert app.computers.calls[-1][1] == "browser.close"

        # 6. Calling-conversation scoping in app_bridge and direct agent dispatch rejects mismatched/missing caller
        for action, action_args in (
            ("verification.surfaces", {"sessionId": other_sid}),
            ("verification.fast", {"url": server.url("/"), "sessionId": other_sid}),
            ("verification.deep", {"url": server.url("/"), "sessionId": other_sid}),
        ):
            with pytest.raises(AppError) as exc_info:
                await app.app_bridge("dispatch", {"action": action, "args": action_args}, sid)
            assert exc_info.value.status == 409
            with pytest.raises(AppError) as exc_direct:
                await app.dispatch(action, action_args, origin="agent", caller_session_id=sid, include_state=False)
            assert exc_direct.value.status == 409
            with pytest.raises(AppError) as exc_no_caller:
                await app.dispatch(action, action_args, origin="agent", caller_session_id=None, include_state=False)
            assert exc_no_caller.value.status == 409
    finally:
        await app.close()
        server.close()


@pytest.mark.asyncio
async def test_local_browser_placement_never_routes_to_remote_peer(tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.smart_tools import SmartToolsManager

    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>Local</title></head><body><button id='go'>Run</button></body></html>"),
    })
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        if app.smart_tools is None:
            app.smart_tools = SmartToolsManager(app)
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]

        # 1. Real Computers.rows() with ONLY a ready remote peer (reachLocal=False):
        #    separate_browser MUST NOT be ready and verification.fast returns not_checked
        #    without ever touching the remote peer.
        remote_calls: list[tuple] = []

        async def _forbid_remote_call(identity, method, params=None, **options):
            remote_calls.append((identity, method, params))
            raise AssertionError(f"Remote peer {identity!r} must never be called for local verification!")

        app.smart_tools.state["servers"].append({
            "id": "remote-peer-1",
            "name": "Remote Windows PC",
            "integration": "amplifier-reach",
            "reachLocal": False,
            "connectionState": "ready",
            "tools": [],
        })
        app.computers.readiness["remote-peer-1"] = {
            "ready": True,
            "device": {"device_id": "dev-remote-1", "access_mode": "browser-only"},
            "capabilities": {"access_mode": "browser-only", "browser": {"available": True}},
            "issues": [],
        }
        app.computers.call = _forbid_remote_call  # type: ignore[method-assign]

        surf_remote_only = await app.dispatch("verification.surfaces", {"sessionId": sid}, include_state=False)
        assert surf_remote_only["result"]["surfaces"]["separate_browser"]["available"] is False
        assert surf_remote_only["result"]["surfaces"]["separate_browser"]["status"] == "unavailable"
        assert surf_remote_only["result"]["available"] == []

        fast_remote_only = await app.dispatch(
            "verification.fast",
            {
                "url": server.url("/"),
                "sessionId": sid,
                "interactions": [{"action": "click", "selector": "#go", "expectText": "Done"}],
            },
            include_state=False,
        )
        assert fast_remote_only["result"]["state"] == "not_checked"
        assert remote_calls == []

        # 2. Real Computers.rows() with ready remote peer FIRST + ready local browser SECOND:
        #    separate_browser resolves ONLY to the local browser row.
        app.smart_tools.state["servers"].append({
            "id": "local-peer-2",
            "name": "This Mac",
            "integration": "amplifier-reach",
            "reachLocal": True,
            "connectionState": "ready",
            "tools": [],
        })
        app.computers.readiness["local-peer-2"] = {
            "ready": True,
            "device": {"device_id": "dev-local-2", "access_mode": "browser-only"},
            "capabilities": {"access_mode": "browser-only", "browser": {"available": True}},
            "issues": [],
        }
        surf_real_mixed = await app.dispatch("verification.surfaces", {"sessionId": sid}, include_state=False)
        assert surf_real_mixed["result"]["surfaces"]["separate_browser"]["available"] is True
        assert surf_real_mixed["result"]["surfaces"]["separate_browser"]["deviceId"] == "local-peer-2"

        # 3. End-to-end verification.fast with ready remote peer FIRST and ready local browser SECOND:
        #    ONLY the local browser is targeted; remote peer receives zero calls.
        mixed = _FakeReachComputers(
            devices=[
                _ready_browser_device("remote-peer-first", reach_local=False),
                _ready_browser_device("local-browser-second", reach_local=True),
            ],
            click_updates_text="Done",
        )
        app.computers = mixed
        surf_mixed = await app.dispatch("verification.surfaces", {"sessionId": sid}, include_state=False)
        assert surf_mixed["result"]["surfaces"]["separate_browser"]["available"] is True
        assert surf_mixed["result"]["surfaces"]["separate_browser"]["deviceId"] == "local-browser-second"

        fast_mixed = await app.dispatch(
            "verification.fast",
            {
                "url": server.url("/"),
                "sessionId": sid,
                "interactions": [{"action": "click", "selector": "#go", "expectText": "Done"}],
            },
            include_state=False,
        )
        assert fast_mixed["result"]["state"] == "verified_fast"
        assert mixed.calls
        assert all(device_id == "local-browser-second" for device_id, _, _ in mixed.calls)
        assert all(device_id != "remote-peer-first" for device_id, _, _ in mixed.calls)
    finally:
        await app.close()
        server.close()


@pytest.mark.asyncio
async def test_fast_verify_revokes_admission_and_interrupts_between_interactions():
    server = _LocalHtmlServer({
        "/": (200, "<html><head><title>Two Steps</title></head><body><button id='first'>One</button><button id='second'>Two</button></body></html>"),
    })
    two_steps = [
        {"name": "step_one", "action": "click", "selector": "#first", "expectText": "Updated"},
        {"name": "step_two", "action": "click", "selector": "#second", "expectText": "Updated"},
    ]
    try:
        # 1. Revoke admission_check BETWEEN interaction 1 and interaction 2:
        #    step 2 MUST NEVER be sent, result is non-certified unknown with clear reason,
        #    and opened verification page is still closed cleanly in finally.
        revoked = {"flag": False}

        def _admission_check() -> None:
            if revoked["flag"]:
                raise AppError("Computer permission was revoked mid-verification.", 403, code="work_execution_scope_invalid")

        computers_revoke = _FakeReachComputers(
            devices=[_ready_browser_device("local-b1")],
            click_updates_text="Updated",
        )
        orig_call = computers_revoke.call

        async def _call_and_revoke_after_first(identity: str, method: str, params: dict | None = None, **options):
            res = await orig_call(identity, method, params, **options)
            if method == "browser.action" and (params or {}).get("action") == "click":
                if (params or {}).get("params", {}).get("selector") == "#first":
                    revoked["flag"] = True
            return res

        computers_revoke.call = _call_and_revoke_after_first  # type: ignore[method-assign]
        res_revoked = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers_revoke),
            url=server.url("/"),
            interactions=two_steps,
            admission_check=_admission_check,
        )
        assert res_revoked["state"] == "unknown"
        assert "revoked" in res_revoked["reason"].lower()
        sent_selectors = [
            p.get("params", {}).get("selector")
            for _, m, p in computers_revoke.calls
            if m == "browser.action" and p.get("action") == "click"
        ]
        assert sent_selectors == ["#first"]
        assert not any(m == "browser.action" and p.get("action") == "console" for _, m, p in computers_revoke.calls)
        assert computers_revoke.calls[-1][1] == "browser.close"

        # 2. Disconnect/revoke local browser readiness BETWEEN interaction 1 and interaction 2:
        #    step 2 MUST NEVER be sent and browser.close is skipped on the revoked device.
        computers_disconnect = _FakeReachComputers(
            devices=[_ready_browser_device("local-b2")],
            click_updates_text="Updated",
        )
        orig_disc = computers_disconnect.call

        async def _call_and_disconnect(identity: str, method: str, params: dict | None = None, **options):
            res = await orig_disc(identity, method, params, **options)
            if method == "browser.action" and (params or {}).get("action") == "click":
                computers_disconnect._devices[0]["browserReady"] = False
            return res

        computers_disconnect.call = _call_and_disconnect  # type: ignore[method-assign]
        res_disc = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers_disconnect),
            url=server.url("/"),
            interactions=two_steps,
        )
        assert res_disc["state"] == "unknown"
        assert "no longer permitted or ready" in res_disc["reason"].lower()
        assert [
            p.get("params", {}).get("selector")
            for _, m, p in computers_disconnect.calls
            if m == "browser.action" and p.get("action") == "click"
        ] == ["#first"]
        assert all(m != "browser.close" for _, m, _ in computers_disconnect.calls)

        # 3. Interrupt via computers.epochs[sid] bump BETWEEN interaction 1 and interaction 2:
        #    running[sid] is registered during verification, step 2 is NEVER sent,
        #    running[sid] is cleaned up in finally, and result is unknown.
        computers_interrupt = _FakeReachComputers(
            devices=[_ready_browser_device("local-b3")],
            click_updates_text="Updated",
        )
        computers_interrupt.epochs = {"chat-1": 0}  # type: ignore[attr-defined]
        computers_interrupt.running = {}  # type: ignore[attr-defined]
        computers_interrupt.activity = {}  # type: ignore[attr-defined]
        observed_running_during_click: list[bool] = []
        orig_int = computers_interrupt.call

        async def _call_and_interrupt(identity: str, method: str, params: dict | None = None, **options):
            if method == "browser.action" and (params or {}).get("action") == "click":
                observed_running_during_click.append(bool(computers_interrupt.running.get("chat-1")))
                res = await orig_int(identity, method, params, **options)
                computers_interrupt.epochs["chat-1"] += 1
                return res
            return await orig_int(identity, method, params, **options)

        computers_interrupt.call = _call_and_interrupt  # type: ignore[method-assign]
        res_int = await dv.verify_web_deliverable_fast(
            _app_with_computers(computers_interrupt),
            url=server.url("/"),
            session_id="chat-1",
            interactions=two_steps,
        )
        assert observed_running_during_click == [True]
        assert res_int["state"] == "unknown"
        assert "interrupted" in res_int["reason"].lower()
        assert [
            p.get("params", {}).get("selector")
            for _, m, p in computers_interrupt.calls
            if m == "browser.action" and p.get("action") == "click"
        ] == ["#first"]
        assert "chat-1" not in computers_interrupt.running
        assert computers_interrupt.calls[-1][1] == "browser.close"
    finally:
        server.close()


@pytest.mark.asyncio
async def test_verification_deep_dispatch_brokered_and_fail_closed(tmp_path, monkeypatch):
    from amplifier_web.service import AppService

    monkeypatch.setenv("OPENAI_API_KEY", "sk-deep-host-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-deep-host-secret")

    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        sid = app.state["selectedSessionId"]

        # 1. Only a remote peer (reachLocal=False) -> not_checked, never stalls or installs
        app.computers = _FakeReachComputers(devices=[_ready_browser_device("remote-only", reach_local=False)])
        res_no_local = await app.dispatch(
            "verification.deep",
            {"url": "http://127.0.0.1:8080/", "criteria": ["Loads cleanly"], "sessionId": sid},
            include_state=False,
        )
        assert res_no_local["accepted"] is True
        assert res_no_local["result"]["state"] == "not_checked"
        assert "no ready local browser" in res_no_local["result"]["reason"].lower()

        # 2. Ready local browser, reality_check NOT installed -> not_checked immediately
        app.computers = _FakeReachComputers(devices=[_ready_browser_device("local-1", reach_local=True)])
        monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: None)
        res_no_rc = await app.dispatch(
            "verification.deep",
            {"url": "http://127.0.0.1:8080/", "criteria": ["Loads cleanly"], "sessionId": sid},
            include_state=False,
        )
        assert res_no_rc["result"]["state"] == "not_checked"
        assert "not installed" in res_no_rc["result"]["reason"].lower()

        # 3. Ready local browser + fake reality_check, NO configured host-brokered runner -> not_checked
        observed_rc: dict = {}

        class _FakeRCLib:
            async def check_software(self, **kwargs):
                observed_rc["kwargs"] = kwargs
                broker = kwargs["intelligence"]
                broker.preflight()
                run = await broker.start(SimpleNamespace(
                    initial_message=kwargs["request"],
                    model=kwargs.get("model") or "host-default",
                    timeout_seconds=kwargs.get("timeout_seconds") or 30,
                    resume=None,
                    environment={"REALITY_CHECK_RUN": "deep-1"},
                    mcp_servers={},
                    path_directories=[],
                ))
                agent_res = await run.result()
                observed_rc["agent_res"] = agent_res

                async def _result():
                    return SimpleNamespace(
                        check_id="chk-deep-1",
                        status="done",
                        session_id=agent_res.session_id,
                        report=agent_res.text,
                        directory=str(tmp_path / "rc-deep-1"),
                    )

                return SimpleNamespace(result=_result)

        monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _FakeRCLib())
        monkeypatch.setattr(dv, "_resolve_host_brokered_runner", lambda *a, **k: None)
        res_no_runner = await app.dispatch(
            "verification.deep",
            {"target": "http://127.0.0.1:8080/", "sessionId": sid},
            include_state=False,
        )
        assert res_no_runner["result"]["state"] == "not_checked"
        assert "not configured" in res_no_runner["result"]["reason"].lower()
        assert observed_rc == {}

        # 4. Ready local browser + fake reality_check + host-brokered runner:
        #    invokes run_reality_check_brokered with ZERO raw API keys in child env!
        seen_envs: list[dict] = []

        async def _broker_runner(ctx: dv.BrokeredRunContext):
            seen_envs.append(dict(ctx.environment))
            return {"text": "Checked criteria cleanly.", "session_id": ctx.owner_session_id}

        app.verification_runner = _broker_runner
        monkeypatch.undo()  # restore _resolve_host_brokered_runner
        monkeypatch.setenv("OPENAI_API_KEY", "sk-deep-host-secret")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-deep-host-secret")
        monkeypatch.setattr(dv, "_import_reality_check_lib", lambda: _FakeRCLib())

        res_brokered = await app.app_bridge(
            "dispatch",
            {
                "action": "verification.deep",
                "args": {
                    "url": "http://127.0.0.1:8080/dashboard",
                    "criteria": ["Button saves budget", "No console errors"],
                    "timeoutSeconds": 30,
                },
            },
            sid,
        )
        assert res_brokered["accepted"] is True
        # Unclassified completed Reality Check report remains fail-closed unknown (never synthetic verified_deep)
        assert res_brokered["result"]["state"] == "unknown"
        assert res_brokered["result"]["surface"] == "reality_check"
        assert observed_rc["kwargs"]["target"] == "http://127.0.0.1:8080/dashboard"
        assert "Button saves budget" in observed_rc["kwargs"]["request"]
        assert "No console errors" in observed_rc["kwargs"]["request"]
        assert observed_rc["kwargs"]["timeout_seconds"] == 30
        assert len(seen_envs) == 1
        assert "OPENAI_API_KEY" not in seen_envs[0]
        assert "ANTHROPIC_API_KEY" not in seen_envs[0]
        assert seen_envs[0] == {"REALITY_CHECK_RUN": "deep-1"}

        # 5. Mid-run admission revocation at preflight fails closed as unknown without invoking runner.
        def _revoke_on_second_call():
            _revoke_on_second_call.calls += 1  # type: ignore[attr-defined]
            if _revoke_on_second_call.calls >= 2:  # type: ignore[attr-defined]
                raise AppError("Admission revoked before Reality Check preflight.", 403, code="work_execution_scope_invalid")

        _revoke_on_second_call.calls = 0  # type: ignore[attr-defined]
        res_preflight_revoked = await dv.verify_deliverable_deep(
            app,
            url="http://127.0.0.1:8080/dashboard",
            session_id=sid,
            timeout_s=30.0,
            admission_check=_revoke_on_second_call,
        )
        assert res_preflight_revoked["state"] == "unknown"
        assert "revoked" in res_preflight_revoked["reason"].lower()
        assert len(seen_envs) == 1
    finally:
        await app.close()
