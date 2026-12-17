"""Tests for voice timing marks, structural Silent replyMode on Realtime,
live /api/voice/reply-mode switching, and exact reversible desktop reflexes.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
import pytest

from amplifier_web import voice_settings
from amplifier_web.errors import AppError
from amplifier_web.performance_diagnostics import PerformanceDiagnostics
from amplifier_web.voice import setup_routes, spoken_reference
from amplifier_web.voice_reflex import match_reflex, reset_session_reflex_state
from test_voice import Service, Socket


class FakeComputers:
    def __init__(self, *, running=None, responses=None):
        self.running = dict(running or {})
        self.selection_epochs: dict[str, int] = {}
        self.calls: list[tuple[str, dict, str, str | None, str | None]] = []
        self.responses = list(responses or [])

    async def dispatch(self, action, args, origin, caller=None, command_id=None):
        self.calls.append((action, args, origin, caller, command_id))
        if self.responses:
            nxt = self.responses.pop(0)
            if isinstance(nxt, BaseException):
                raise nxt
            return nxt(action, args) if callable(nxt) else nxt
        return {"accepted": True, "effects": [], "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}}


class FakeInk:
    def __init__(self):
        self.calls: list[tuple[str, dict]] = []

    async def dispatch(self, action, args):
        self.calls.append((action, args))
        return {"accepted": True, "effects": [], "result": {}}


def _make_memory_db():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE commands (id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT)")
    return conn


@pytest.fixture
async def fast_voice_http(aiohttp_client, tmp_path):
    reset_session_reflex_state()
    service = Service()
    service.data_dir, service.default_workspace = tmp_path / "app", tmp_path
    service.state["sessions"][0]["workspace"] = str(tmp_path)
    service._refresh_shared_preferences = lambda: None
    service.performance_diagnostics = PerformanceDiagnostics()
    service.ink_overlay = FakeInk()
    service.computers = FakeComputers()
    service.db = _make_memory_db()
    app = web.Application()
    app["service"] = service
    manager = service.voice_service = setup_routes(app)
    socket = Socket()
    manager.api_key, manager.owns_http = "fixture-key", False
    manager.http = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    manager.request = AsyncMock(return_value=(
        {"session": {"id": "call-silent"}, "transport": {"sdp": "answer"}},
        "answer",
        {"Location": "/v1/realtime/calls/call-silent"},
    ))
    client = await aiohttp_client(app)
    yield client, manager, socket, service
    if manager.call:
        manager.call.final.set()
    service.db.close()
    reset_session_reflex_state()


def _provider_session(manager, provider="realtime"):
    kwargs = manager.request.call_args.kwargs
    if provider == "live":
        return kwargs["json"]["session"]
    return json.loads(next(v for h, _, v in kwargs["data"]._fields if h["name"] == "session"))


async def test_silent_connect_selects_realtime_and_rejects_explicit_live(fast_voice_http):
    client, manager, _, _ = fast_voice_http
    bad = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "live", "replyMode": "silent"})
    assert bad.status == 409
    assert (await bad.json())["code"] == "unsupported_reply_mode"

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    body = await resp.json()
    assert body["provider"] == "realtime"
    assert body["model"] == "gpt-realtime-2.1"
    assert body["replyMode"] == "silent"
    cfg = _provider_session(manager, "realtime")
    assert cfg["output_modalities"] == ["text"]
    assert cfg["audio"]["input"]["turn_detection"]["create_response"] is False


async def test_live_reply_mode_toggle_updates_realtime_session_without_reconnect(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]

    r1 = await client.post("/api/voice/reply-mode", json={"id": call_id, "replyMode": "spoken"})
    assert r1.status == 200
    assert (await r1.json())["replyMode"] == "spoken"
    assert service.statuses[-1]["replyMode"] == "spoken"
    upd1 = [e for e in socket.sent if e.get("type") == "session.update"][-1]["session"]
    assert upd1["output_modalities"] == ["audio"]
    assert upd1["audio"]["input"]["turn_detection"]["create_response"] is True

    manager.call.realtime_responding = True
    manager.call.realtime_playing = True
    r2 = await client.post("/api/voice/reply-mode", json={"id": call_id, "replyMode": "silent"})
    assert r2.status == 200
    assert (await r2.json())["replyMode"] == "silent"
    sent_types = [e.get("type") for e in socket.sent]
    assert "response.cancel" in sent_types
    assert "output_audio_buffer.clear" in sent_types
    upd2 = [e for e in socket.sent if e.get("type") == "session.update"][-1]["session"]
    assert upd2["output_modalities"] == ["text"]
    assert upd2["audio"]["input"]["turn_detection"]["create_response"] is False


async def test_silent_ptt_commit_never_sends_response_create_or_double_executes(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    resp = await client.post(
        "/api/voice/connect",
        json={"sdp": "v=0", "provider": "auto", "micMode": "push_to_talk", "replyMode": "silent"},
    )
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    commit = await client.post("/api/voice/ptt", json={"id": call_id, "action": "commit"})
    assert commit.status == 200
    assert any(e.get("type") == "input_audio_buffer.commit" for e in socket.sent)
    assert not any(e.get("type") == "response.create" for e in socket.sent)

    # Late provider function call in Silent mode must be ignored, not executed twice.
    await manager.call.handle({
        "type": "response.function_call_arguments.done",
        "call_id": "late-fn-1",
        "name": "amplifier_delegate",
        "arguments": json.dumps({"text": "Close this tab"}),
    })
    if manager.call.tasks:
        await asyncio.gather(*list(manager.call.tasks))
    assert service.computers.calls == []
    assert service.calls == []


async def test_reply_mode_configuration_persists_independently(fast_voice_http):
    client, _, _, service = fast_voice_http
    result = await voice_settings.dispatch(service, "voice.configure", {"replyMode": "silent"})
    assert result["replyMode"] == "silent"
    cfg = await (await client.get("/api/voice/config")).json()
    assert cfg["replyMode"] == "silent"


def test_match_reflex_strict_boundaries_and_stutters():
    assert match_reflex("Switch-switch over to my personal Edge profile").kind == "focus"
    assert match_reflex("Switch-switch over to my personal Edge profile").query == "personal Edge profile"
    assert match_reflex("OK, go and scroll the page down").kind == "scroll"
    assert match_reflex("Yeah, close the tab").kind == "tab_close"
    assert match_reflex("All right, switch back to Amplifier").query == "Amplifier"
    assert match_reflex("Clear ink").kind == "clear_ink"
    assert match_reflex("Show me how this works") is None
    assert match_reflex("Go to sleep") is None
    assert match_reflex("Scroll down and then email Alex") is None
    assert match_reflex("Switch to it") is None


async def test_silent_reflex_executes_once_excludes_from_spoken_reference_and_records_timing(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    active_tab = {
        "kind": "browser",
        "route": "browser_extension",
        "profile_id": "prof-personal",
        "connection_id": "conn-1",
        "tab_id": 999,
        "window_id": 100,
        "active": True,
        "last_accessed": 1000.0,
    }
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call
    # Seed the recorded user transcript bubble as AppService.record_voice_transcript would.
    service.state["sessions"][0]["messages"].append({
        "role": "user", "text": "Scroll down", "via": "call", "voiceId": call.id, "voiceItemId": "item-scroll-1",
    })

    await call.handle({"type": "input_audio_buffer.speech_stopped"})
    assert call.realtime_awaiting_vad_response is False
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-scroll-1",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    assert not any(e.get("type") == "response.create" for e in socket.sent)
    # Handled reflex user bubble must NEVER reappear in spoken_reference as priorAttempt: unconfirmed.
    assert spoken_reference(service.state["sessions"][0], set()) == []
    reflex_msgs = [m for m in service.state["sessions"][0]["messages"] if m.get("source") == "voice_reflex"]
    assert len(reflex_msgs) == 1
    assert reflex_msgs[0]["voiceReflex"] == {"action": "scroll", "target": "tab:999", "outcome": "verified"}
    timings = list(service.performance_diagnostics.runtime_timings)
    assert any(
        t["kind"] == "voice.copilot" and "reach.dispatch.start" in t["marks"] and "receipt.recorded" in t["marks"]
        for t in timings
    )


async def test_unresolved_target_or_missing_computer_escalates_with_zero_db_collision(fast_voice_http):
    client, manager, _, service = fast_voice_http
    service.computers.responses = [AppError("Choose or connect a computer first.", 409)]
    service.result.set()
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-noconn",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # Zero command row reserved by failed reflex -> clean escalation to voice_delegate!
    assert service.db.execute("SELECT COUNT(*) FROM commands").fetchone()[0] == 0
    assert len(service.calls) == 1


async def test_reobserve_required_reuses_work_and_uncertain_exception_never_replays(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 77, "window_id": 10, "active": True, "last_accessed": 50.0,
    }
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        {"accepted": True, "result": {"isError": True, "content": [{"type": "text", "text": json.dumps({
            "result": {"status": "not_started", "code": "reobserve_required", "effect": "none", "work": "work_fresh_1"}
        })}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-reobs",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))
    bound_call = service.computers.calls[-1][1]["arguments"]["params"]
    assert bound_call["work"] == "work_fresh_1"

    # Now verify an uncertain runtime exception NEVER replays under a :compat command ID.
    service.computers.calls.clear()
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        RuntimeError("connection lost mid-action"),
    ]
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-uncertain",
        "transcript": "Close this tab",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))
    assert len([c for c in service.computers.calls if c[0] == "computers.call"]) == 1


async def test_close_tab_always_queries_fresh_active_tab_and_never_uses_stale_cache(fast_voice_http):
    client, manager, _, service = fast_voice_http
    tab_a = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 101, "window_id": 10, "active": True, "last_accessed": 100.0,
    }
    tab_b = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 202, "window_id": 10, "active": True, "last_accessed": 200.0,
    }
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": tab_a}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": tab_b}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call
    await call.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "i1", "transcript": "Scroll down"})
    if call.tasks:
        await asyncio.gather(*list(call.tasks))
    await call.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "i2", "transcript": "Close this tab"})
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    close_call = service.computers.calls[-1][1]["arguments"]["params"]
    assert close_call["action"] == "tab_close"
    assert close_call["params"]["tab_id"] == 202  # Fresh tab B, NOT stale cached tab A!


async def test_silent_focus_personal_edge_profile_with_synthetic_accounts(fast_voice_http):
    client, manager, _, service = fast_voice_http
    caps = {
        "browser": {
            "extension": {
                "profiles": [
                    {
                        "profile_id": "p-personal",
                        "connection_id": "c-personal",
                        "name": "Personal",
                        "account": "user@personal.example",
                        "windows": [{"id": 555}],
                    },
                    {
                        "profile_id": "p-work",
                        "connection_id": "c-work",
                        "name": "Work",
                        "account": "user@work.example",
                        "windows": [{"id": 777}],
                    },
                ]
            }
        }
    }
    service.computers.responses = [
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps(caps)}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"result": [
            {"tab_id": 99, "window_id": 999, "active": True},
            {"tab_id": 42, "window_id": 555, "active": True},
        ]}})}]}},
    ]
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-edge-1",
        "transcript": "Switch over to my personal Edge profile",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    focus_call = service.computers.calls[1][1]["arguments"]
    assert focus_call["params"]["params"] == {"window_id": 555, "focused": True}
    assert focus_call["params"]["target"]["profile_id"] == "p-personal"
