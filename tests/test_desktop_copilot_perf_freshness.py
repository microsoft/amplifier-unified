"""Tests for Reach per-stage timing telemetry, clipboard_capture overlay exclusions,
stale_observation non-takeover/non-retry handling, focus_profile AppError fallback,
and desktop-copilot / Silent voice fast-loop guidance.
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web.builtin_behaviors import resource_root
from amplifier_web.computers import CALL, _extract_takeover_signal
from amplifier_web.errors import AppError
from amplifier_web.performance_diagnostics import PerformanceDiagnostics, timing_metadata
from amplifier_web.voice import VoiceCall
from amplifier_web.voice_reflex import _execute_plan, _reach_action_fast, reset_session_reflex_state
from tests.test_ink_overlay_and_copilot import computer_service, ink_service


def _mcp_text_envelope(payload_obj: dict, *, is_error: bool = False) -> dict:
    """Build Reach's actual MCP response shape: JSON text block in content[], no structuredContent."""
    return {
        "isError": is_error,
        "content": [{"type": "text", "text": json.dumps(payload_obj)}],
    }


def test_timing_metadata_allowlists_reach_op_operations_marks_and_bounded_timings() -> None:
    row = timing_metadata({
        "kind": "reach.op",
        "operation": "desktop.observe",
        "outcome": "completed",
        "marks": {
            "start": 100,
            "lease.start": 120,
            "lease.ack": 135,
            "reach.start": 140,
            "reach.end": 220,
            "end": 230,
            "evil.mark": 999,
        },
        "reachTimings": {
            "capture_ms": 42.5,
            "encode_ms": 3.4,
            "settle_ms": 0.0,
            "bytes": 213000,
            "secret_text": "drop-me",
        },
    })
    assert row["kind"] == "reach.op"
    assert row["operation"] == "desktop.observe"
    assert set(row["marks"]) == {"start", "lease.start", "lease.ack", "reach.start", "reach.end", "end"}
    assert row["reachTimings"] == {"capture_ms": 42.5, "encode_ms": 3.4, "settle_ms": 0.0, "bytes": 213000}

    # Malformed values on recognized timing keys never raise (including 10**400 OverflowError)
    # and unknown/content-like operation names collapse to 'reach.other'.
    malformed = timing_metadata({
        "kind": "reach.op",
        "operation": "user-secret-prompt-text",
        "marks": {"start": 1, "end": 2},
        "reachTimings": {
            "bytes": 10**400,
            "capture_ms": float("nan"),
            "encode_ms": float("inf"),
            "settle_ms": -1.0,
            "wait_ms": True,
            "execute_ms": "12",
            "total_ms": 1e308,
        },
    })
    assert malformed["operation"] == "reach.other"
    assert "reachTimings" not in malformed


def test_inject_overlay_exclusions_covers_clipboard_capture_and_precedence(computer_service) -> None:
    service = ink_service(computer_service)
    manager = service.computers
    manager.readiness["fixture"] = {
        "capabilities": {"native": {"overlay_exclusion": True}},
        "device": {"protocol": {"features": ["overlay-exclusion"]}},
    }
    service.ink_overlay.overlay_window_ids = lambda identity, is_local=True: [9588, 9589]

    # Standalone clipboard_capture merges inner + outer exclude_window_ids with overlay IDs.
    args = {
        "method": "desktop.action",
        "params": {
            "target": {"kind": "display"},
            "action": "clipboard_capture",
            "exclude_window_ids": [50],
            "params": {"exclude_window_ids": [100]},
        },
    }
    injected = manager._inject_overlay_exclusions("fixture", CALL, args)
    assert injected["params"]["params"]["exclude_window_ids"] == [50, 100, 9588, 9589]

    # Inside operations.batch (including params: None), clipboard_capture gets overlay IDs injected.
    batch_args = {
        "method": "operations.batch",
        "params": {
            "steps": [
                {
                    "method": "desktop.action",
                    "params": {"target": {"kind": "display"}, "action": "clipboard_capture", "params": None},
                },
                {"method": "desktop.observe", "params": {"target": {"kind": "display"}}},
            ]
        },
    }
    injected_batch = manager._inject_overlay_exclusions("fixture", CALL, batch_args)
    assert injected_batch["params"]["steps"][0]["params"]["params"]["exclude_window_ids"] == [9588, 9589]
    assert injected_batch["params"]["steps"][1]["params"]["exclude_window_ids"] == [9588, 9589]

    # Explicit include_overlays=True (either top-level or nested) skips exclusion injection;
    # inner include_overlays=False overrides outer True.
    for opt_in in (
        {"target": {"kind": "display"}, "action": "clipboard_capture", "include_overlays": True, "params": {}},
        {"target": {"kind": "display"}, "action": "clipboard_capture", "params": {"include_overlays": True}},
    ):
        skipped = manager._inject_overlay_exclusions("fixture", CALL, {"method": "desktop.action", "params": opt_in})
        assert "exclude_window_ids" not in skipped["params"]["params"]

    inner_false = manager._inject_overlay_exclusions(
        "fixture",
        CALL,
        {
            "method": "desktop.action",
            "params": {
                "target": {"kind": "display"},
                "action": "clipboard_capture",
                "include_overlays": True,
                "params": {"include_overlays": False},
            },
        },
    )
    assert inner_false["params"]["params"]["exclude_window_ids"] == [9588, 9589]


async def test_computers_dispatch_records_real_wire_stale_and_batch_timings_and_tokenizes_work(
    computer_service, monkeypatch
) -> None:
    service = ink_service(computer_service)
    service.performance_diagnostics = PerformanceDiagnostics()
    manager = service.computers

    # 1. Real Reach MCP wire shape for stale_observation: isError=True, JSON text in content[], no structuredContent.
    raw_work = {"incarnation": "inc-abc", "generations": {"device": 1, "macos:window:42": 0}}
    stale_envelope = _mcp_text_envelope(
        {
            "request_id": "req-stale-1",
            "device_id": "dev-1",
            "timings": {"wait_ms": 0.0, "execute_ms": 14.2, "total_ms": 15.0},
            "result": {
                "status": "not_started",
                "code": "stale_observation",
                "effect": "none",
                "reason": "window_resized",
                "target": {"id": "macos:window:42", "geometry": {"width": 960, "height": 720}},
                "observation": {"screenshot": {"mime_type": "image/jpeg"}},
                "work": raw_work,
            },
        },
        is_error=True,
    )
    assert _extract_takeover_signal(stale_envelope) is None

    monkeypatch.setattr(manager, "tool", AsyncMock(return_value=stale_envelope))
    res = await manager._dispatch(
        "computers.call",
        {
            "sessionId": "chat-a",
            "deviceId": "fixture",
            "name": CALL,
            "arguments": {"method": "desktop.action", "params": {"action": "click", "target": {"id": "macos:window:42"}}},
        },
        "agent",
        "chat-a",
    )
    # stale_observation MUST NOT trigger user takeover platter or reobserve_required gate.
    assert ("chat-a", "fixture") not in manager.reobserve_required
    assert service.ink_overlay.project("chat-a")["items"] == []
    # Work object inside the real MCP text block is tokenized into an opaque handle.
    tokenized_body = json.loads(res["result"]["content"][0]["text"])
    assert isinstance(tokenized_body["result"]["work"], str)
    assert tokenized_body["result"]["work"].startswith("work_")

    recorded = [r for r in service.performance_diagnostics.runtime_timings if r.get("kind") == "reach.op"]
    assert len(recorded) == 1
    entry = recorded[0]
    assert entry["operation"] == "desktop.action"
    assert entry["outcome"] == "failed"
    assert {"start", "lease.start", "lease.ack", "reach.start", "reach.end", "end"}.issubset(entry["marks"])
    assert entry["reachTimings"] == {"wait_ms": 0.0, "execute_ms": 14.2, "total_ms": 15.0}

    # 2. Batch response aggregates nested step stage timings alongside outer total_ms.
    batch_envelope = _mcp_text_envelope(
        {
            "request_id": "req-batch-1",
            "status": "complete",
            "timings": {"total_ms": 165.4},
            "steps": [
                {"method": "desktop.action", "result": {"timings": {"wait_ms": 0.0, "execute_ms": 12.1, "total_ms": 12.5}}},
                {
                    "method": "desktop.observe",
                    "result": {"timings": {"settle_ms": 60.0, "capture_ms": 84.0, "encode_ms": 3.4, "bytes": 213000, "total_ms": 148.0}},
                },
            ],
        },
        is_error=False,
    )
    monkeypatch.setattr(manager, "tool", AsyncMock(return_value=batch_envelope))
    await manager._dispatch(
        "computers.call",
        {
            "sessionId": "chat-a",
            "deviceId": "fixture",
            "name": CALL,
            "arguments": {"method": "operations.batch", "params": {"steps": []}},
        },
        "agent",
        "chat-a",
    )
    batch_entry = [r for r in service.performance_diagnostics.runtime_timings if r.get("operation") == "operations.batch"][-1]
    assert batch_entry["reachTimings"] == {
        "wait_ms": 0.0,
        "execute_ms": 12.1,
        "settle_ms": 60.0,
        "capture_ms": 84.0,
        "encode_ms": 3.4,
        "bytes": 213000,
        "total_ms": 165.4,
    }


async def test_voice_reflex_does_not_auto_retry_stale_observation_real_wire_shape() -> None:
    calls: list[dict] = []

    class FakeComputers:
        async def dispatch(self, action, args, origin, caller=None, command_id=None):
            calls.append({"action": action, "args": args, "command_id": command_id})
            return {
                "accepted": True,
                "result": _mcp_text_envelope(
                    {
                        "request_id": "r1",
                        "result": {
                            "status": "not_started",
                            "code": "stale_observation",
                            "effect": "none",
                            "reason": "window_resized",
                            "message": "Selected window resized.",
                            "work": "work_stale_token",
                        },
                    },
                    is_error=True,
                ),
            }

    res = await _reach_action_fast(
        FakeComputers(),
        "chat-a",
        "desktop.action",
        {"target": {"id": "macos:window:42"}, "action": "click", "params": {"x": 5, "y": 5}},
        command_id="cmd-stale-1",
        observe_method="desktop.observe",
        observe_params={"target": {"id": "macos:window:42"}},
    )
    assert len(calls) == 1
    body = json.loads(res["result"]["content"][0]["text"])
    assert body["result"]["code"] == "stale_observation"


async def test_focus_profile_takeover_recovery_distinct_retry_id_fallback_and_cancel() -> None:
    reset_session_reflex_state("chat-focus")
    plan = {
        "kind": "focus_profile",
        "win_id": 77,
        "profile": {"profile_id": "prof-work", "connection_id": "conn-1", "name": "Work", "account": "work@contoso.com"},
    }

    def make_computers(fail_targets_with: BaseException, seen: list[tuple[str, str | None]]):
        focus_calls = 0

        async def dispatch(action, args, origin, caller=None, command_id=None):
            nonlocal focus_calls
            if action == "computers.targets":
                seen.append(("computers.targets", command_id))
                raise fail_targets_with
            method = args["arguments"]["method"]
            params = args["arguments"].get("params", {})
            seen.append((method, command_id))
            if method == "browser.action" and params.get("action") == "window_update":
                focus_calls += 1
                # Double Reach reobserve_required: first returns a work handle (retried by _reach_action_fast
                # using ':bound'), second ALSO returns reobserve_required so focus_profile observes and
                # retries using a distinct ':retry' command_id (never colliding with ':bound').
                if focus_calls == 1:
                    return {
                        "accepted": True,
                        "result": _mcp_text_envelope(
                            {"result": {"status": "not_started", "code": "reobserve_required", "effect": "none", "work": "w1"}},
                            is_error=True,
                        ),
                    }
                if focus_calls == 2:
                    return {
                        "accepted": True,
                        "result": _mcp_text_envelope(
                            {"result": {"status": "not_started", "code": "reobserve_required", "effect": "none"}},
                            is_error=True,
                        ),
                    }
                return {"accepted": True, "result": _mcp_text_envelope({"result": {"status": "completed"}})}
            if method == "desktop.observe":
                return {"accepted": True, "result": _mcp_text_envelope({"target": {"kind": "display"}})}
            return {"accepted": True, "result": _mcp_text_envelope({"result": []})}

        return SimpleNamespace(dispatch=dispatch)

    # 1. Double reobserve_required + AppError from computers.targets -> falls back to desktop.observe
    # and retries with distinct command IDs (never reusing ':focus_prof:bound').
    seen: list[tuple[str, str | None]] = []
    out = await _execute_plan(
        make_computers(AppError("Extension offline", 409), seen),
        "chat-focus",
        plan,
        command_id="cmd-focus-1",
        timing=None,
    )
    assert out.handled is True
    assert out.outcome == "verified"
    focus_ids = [cid for method, cid in seen if method == "browser.action"]
    assert focus_ids[:3] == ["cmd-focus-1:focus_prof", "cmd-focus-1:focus_prof:bound", "cmd-focus-1:focus_prof:retry"]
    assert any(method == "desktop.observe" for method, _ in seen)

    # 2. asyncio.CancelledError propagates immediately instead of being swallowed.
    reset_session_reflex_state("chat-focus")
    with pytest.raises(asyncio.CancelledError):
        await _execute_plan(
            make_computers(asyncio.CancelledError(), []),
            "chat-focus",
            plan,
            command_id="cmd-focus-2",
            timing=None,
        )


async def test_desktop_copilot_context_and_silent_voice_guidance_cover_fast_batch_and_edge() -> None:
    context = (resource_root() / "context/desktop-copilot.md").read_text(encoding="utf-8")
    assert len(context.splitlines()) <= 70
    for expected in ('detail: "fast"', "Microsoft Edge", "settle_ms", "stale_observation", "if present"):
        assert expected in context

    captured: list[str] = []

    class StubService:
        state = {"sessions": [{"id": "s1", "messages": []}]}

        async def voice_delegate(self, prompt, **kwargs):
            captured.append(prompt)
            return {"accepted": False}

    call = VoiceCall.__new__(VoiceCall)
    call.id = "c1"
    call.session_id = "s1"
    call.reply_mode = "silent"
    call.service = StubService()
    call.closing = False
    call.closed = False
    call.user_item_ids = set()
    call.pending_delegations = {}
    call.request_revision = 0
    call.input_revisions = {}
    call.accept_delegation = lambda did: None  # type: ignore[method-assign]

    await call.execute("check my tabs", "d1")
    assert len(captured) == 1
    prompt = captured[0]
    for expected in ("detail: 'fast'", "Microsoft Edge", "settle_ms", "stale_observation", "if available"):
        assert expected in prompt
