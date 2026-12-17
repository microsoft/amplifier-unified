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
from amplifier_web.ink_overlay import _DEFINITIONS as INK_DEFINITIONS
from amplifier_web.performance_diagnostics import PerformanceDiagnostics
from amplifier_web.voice import (
    VoiceError,
    _is_ignorable_silent_transcript,
    setup_routes,
    spoken_reference,
)
from amplifier_web.voice_input_projection import decode as decode_voice_input
from amplifier_web.voice_reflex import is_correction_utterance, match_reflex, reset_session_reflex_state
from jsonschema import validate as jsonschema_validate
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


async def test_realtime_transcription_language_pin_connect_update_and_auto(fast_voice_http):
    client, manager, socket, service = fast_voice_http

    # 1. Default pins language="en" on connect AND on live reply-mode session.update.
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    cfg = _provider_session(manager, "realtime")
    assert cfg["audio"]["input"]["transcription"] == {"model": "gpt-4o-transcribe", "language": "en"}

    toggle = await client.post("/api/voice/reply-mode", json={"id": call_id, "replyMode": "spoken"})
    assert toggle.status == 200
    upd = [e for e in socket.sent if e.get("type") == "session.update"][-1]["session"]
    assert upd["audio"]["input"]["transcription"] == {"model": "gpt-4o-transcribe", "language": "en"}
    await client.post("/api/voice/end", json={"id": call_id})

    # 2. Custom language via voice.configure persists and pins on connect.
    configured = await voice_settings.dispatch(service, "voice.configure", {"voiceLanguage": "es"})
    assert configured["voiceLanguage"] == "es"
    resp2 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp2.status == 200
    cfg2 = _provider_session(manager, "realtime")
    assert cfg2["audio"]["input"]["transcription"] == {"model": "gpt-4o-transcribe", "language": "es"}
    await client.post("/api/voice/end", json={"id": (await resp2.json())["id"]})

    # 3. "auto" omits language key entirely so Realtime auto-detects.
    configured_auto = await voice_settings.dispatch(service, "voice.configure", {"voiceLanguage": "auto"})
    assert configured_auto["voiceLanguage"] == "auto"
    resp3 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp3.status == 200
    cfg3 = _provider_session(manager, "realtime")
    assert cfg3["audio"]["input"]["transcription"] == {"model": "gpt-4o-transcribe"}
    await client.post("/api/voice/end", json={"id": (await resp3.json())["id"]})

    # 4. Invalid language is rejected cleanly.
    with pytest.raises(VoiceError) as exc_info:
        await voice_settings.dispatch(service, "voice.configure", {"voiceLanguage": "english please!"})
    assert exc_info.value.status == 400
    assert exc_info.value.code == "invalid_voice_language"


def test_silent_transcript_noise_filter_rules():
    for empty in ("", "   ", "...", "?!", "---"):
        ignored, reason = _is_ignorable_silent_transcript(empty)
        assert ignored is True and reason in {"empty", "punctuation_only"}

    for filler in ("uh", "Um.", "uhh", "umm", "hm", "hmm?", "mm", "mhm", "er", "erm", "ah", "eh", "oh", "huh", "uh, um"):
        ignored, reason = _is_ignorable_silent_transcript(filler)
        assert ignored is True and reason == "filler", (filler, ignored, reason)

    for cmd in ("back", "forward", "stop", "pause", "resume", "yes", "no", "close",
                "clear", "scroll", "up", "down", "cancel", "done", "okay", "ok", "zoom"):
        ignored, reason = _is_ignorable_silent_transcript(cmd)
        assert ignored is False and reason is None, (cmd, ignored, reason)

    for phantom in (
        "Bhuel, cad is féidir liom cabhrú leat?",
        "Thanks for watching!",
        "Thank you for watching.",
        "Subtitles by Amara.org",
        "Please subscribe.",
    ):
        ignored, reason = _is_ignorable_silent_transcript(phantom, language="en")
        assert ignored is True and reason == "hallucination", (phantom, ignored, reason)

    # Non-Latin-script-only hallucination rejected when pinned to English, allowed for auto/native language.
    assert _is_ignorable_silent_transcript("ご視聴ありがとうございました", language="en") == (True, "non_latin_script")
    assert _is_ignorable_silent_transcript("ご視聴ありがとうございました", language="auto") == (False, None)
    assert _is_ignorable_silent_transcript("ご視聴ありがとうございました", language="ja") == (False, None)
    # Real speech preceded by a filler is never dropped.
    assert _is_ignorable_silent_transcript("uh, scroll down", language="en") == (False, None)


async def test_at1_silent_phantom_and_filler_transcripts_never_trigger_turns_chat_or_ink(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    samples = [
        ("noise-gaelic", "Bhuel, cad is féidir liom cabhrú leat?"),
        ("noise-uh", "uh"),
        ("noise-watch", "Thanks for watching!"),
        ("noise-punct", "..."),
    ]
    for item_id, text in samples:
        await call.handle({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": item_id,
            "transcript": text,
        })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    assert service.transcripts == []
    assert service.state["sessions"][0]["messages"] == []
    assert service.ink_overlay.calls == []
    assert not any(e.get("type") == "response.create" for e in socket.sent)

    ignored_ops = [
        t["operation"] for t in service.performance_diagnostics.runtime_timings
        if t["kind"] == "voice.copilot" and str(t.get("operation", "")).startswith("ignored_noise:")
    ]
    assert "ignored_noise:hallucination" in ignored_ops
    assert "ignored_noise:filler" in ignored_ops
    assert "ignored_noise:punctuation_only" in ignored_ops


async def test_at1_hangup_pauses_unfinished_work_and_durable_platter_survives_call_end(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    service.dispatch = AsyncMock(return_value={"accepted": True, "result": {"state": "requested"}})
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    call = manager.call

    # Simulate an active unfinished turn on this session while a Silent delegated request is in flight.
    service.state["sessions"][0].update(
        status="working",
        interruptionRevision=4,
        collaborationGeneration={"id": "gen-active-1", "interruptionRevision": 4},
    )
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-work-1",
        "transcript": "Compare the Stranger Things listings and summarize the best deal",
    })
    await asyncio.sleep(0)
    assert len(service.calls) == 1
    delegated_prompt, cmd_id, _ = service.calls[0]
    assert "ink.upsert" in delegated_prompt
    assert "clipboard_capture" in delegated_prompt
    assert "pauses unfinished work" in delegated_prompt
    decoded = decode_voice_input(delegated_prompt, cmd_id)
    assert decoded is not None and "Stranger Things" in decoded["text"]

    # Hangup mid-run stops listening and pauses unfinished work via conversation.pause.
    end_resp = await client.post("/api/voice/end", json={"id": call_id})
    assert end_resp.status == 200
    end_body = await end_resp.json()
    assert end_body["closed"] is True
    assert end_body["workPaused"] is True
    assert end_body["workContinues"] is False
    assert call.closed is True and socket.closed is True
    service.dispatch.assert_awaited_once_with(
        "conversation.pause",
        {"sessionId": "main", "generationId": "gen-active-1", "interruptionRevision": 4},
        origin="ui",
        command_id=f"voice-hangup-pause:{call_id}:gen-active-1",
    )

    # Hangup-pause notice is surfaced as a persistent ink.upsert callout platter (not 6s ink.status).
    pause_upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(pause_upserts) == 1
    assert "Paused — call ended." in pause_upserts[0]["kind"]["text"]
    jsonschema_validate(pause_upserts[0], INK_DEFINITIONS["ink.upsert"][1])

    # When the in-flight Silent reply completes AFTER call end, its durable platter STILL lands on screen.
    service.result.set()
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    all_upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(all_upserts) == 2
    final_platter = all_upserts[-1]
    assert final_platter["id"] == "voice-reply-main"
    assert final_platter["kind"] == {"type": "callout", "text": "Verified work result"}
    jsonschema_validate(final_platter, INK_DEFINITIONS["ink.upsert"][1])
    assert not any(action == "ink.status" for action, _ in service.ink_overlay.calls)


def test_at2_match_reflex_top_bottom_and_correction_prefixes():
    top = match_reflex("Scroll all the way to the top")
    assert top is not None and top.kind == "scroll" and top.direction == -1 and top.edge == "top" and top.correction is False

    go_top = match_reflex("Go all the way to the top")
    assert go_top is not None and go_top.edge == "top" and go_top.direction == -1

    corr_bottom = match_reflex("Actually, no, let's just scroll back to the bottom")
    assert corr_bottom is not None
    assert corr_bottom.kind == "scroll" and corr_bottom.direction == 1 and corr_bottom.edge == "bottom"
    assert corr_bottom.correction is True

    for phrase in (
        "Actually no, scroll to the bottom",
        "Wait, no, scroll down",
        "Never mind, go back",
        "No, close this tab",
    ):
        cmd = match_reflex(phrase)
        assert cmd is not None and cmd.correction is True, phrase

    # Bare "no" or conversational corrections without a reflex verb must escalate (not match a reflex).
    assert match_reflex("No") is None
    assert match_reflex("Actually, no, summarize the second listing instead") is None
    assert is_correction_utterance("Actually, no, summarize the second listing instead") is True


async def test_at2_mid_flight_spoken_correction_cancels_inflight_scroll_and_surfaces_platter(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser",
        "route": "browser_extension",
        "profile_id": "p1",
        "connection_id": "c1",
        "tab_id": 88,
        "window_id": 12,
        "active": True,
        "last_accessed": 500.0,
    }
    first_scroll_started = asyncio.Event()
    first_scroll_cancelled = False

    async def scripted_dispatch(action, args, origin, caller=None, command_id=None):
        nonlocal first_scroll_cancelled
        service.computers.calls.append((action, args, origin, caller, command_id))
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        params = (args.get("arguments") or {}).get("params") or {}
        delta_y = (params.get("params") or {}).get("delta_y", 0)
        if delta_y < 0:
            first_scroll_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                first_scroll_cancelled = True
                raise
        return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}}

    service.computers.dispatch = scripted_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    # 1. Start slow upward scroll-to-top reflex.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-top-1",
        "transcript": "Scroll all the way to the top",
    })
    await asyncio.wait_for(first_scroll_started.wait(), timeout=2.0)

    # 2. Spoken mid-flight correction arrives -> cancels upward scroll and scrolls to bottom immediately.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-corr-2",
        "transcript": "Actually, no, scroll back to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert first_scroll_cancelled is True
    assert service.calls == []
    scroll_deltas = [
        ((c[1].get("arguments") or {}).get("params") or {}).get("params", {}).get("delta_y")
        for c in service.computers.calls
        if c[0] == "computers.call"
    ]
    assert scroll_deltas == [-2400, 2400]

    # Durable platter confirms the correction.
    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 1
    assert "Correction received" in upserts[0]["kind"]["text"]
    assert "Scrolled to the bottom." in upserts[0]["kind"]["text"]
    jsonschema_validate(upserts[0], INK_DEFINITIONS["ink.upsert"][1])


async def test_at2_correction_reflex_runs_immediately_while_amplifier_turn_is_working(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser",
        "route": "browser_extension",
        "profile_id": "p1",
        "connection_id": "c1",
        "tab_id": 55,
        "window_id": 15,
        "active": True,
        "last_accessed": 900.0,
    }
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    service.state["sessions"][0]["status"] = "working"

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-corr-working",
        "transcript": "Actually, no, scroll back to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    scroll_call = service.computers.calls[-1][1]["arguments"]["params"]
    assert scroll_call["action"] == "scroll"
    assert scroll_call["params"]["delta_y"] == 2400
    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 1 and "Correction received" in upserts[0]["kind"]["text"]
