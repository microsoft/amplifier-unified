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
from amplifier_web.service import ACTION_DEFINITIONS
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

    # 4. Invalid language (including > 16 chars) is rejected cleanly.
    for bad_lang in ("english please!", "en-latn-us-x-verylongtag"):
        with pytest.raises(VoiceError) as exc_info:
            await voice_settings.dispatch(service, "voice.configure", {"voiceLanguage": bad_lang})
        assert exc_info.value.status == 400
        assert exc_info.value.code == "invalid_voice_language"


def test_silent_transcript_noise_filter_rules():
    for empty in ("", "   ", "...", "?!", "---"):
        for lang in ("en", "ga", "ja", "auto"):
            ignored, reason = _is_ignorable_silent_transcript(empty, language=lang)
            assert ignored is True and reason in {"empty", "punctuation_only"}, (empty, lang)

    for filler in ("uh", "Um.", "uhh", "umm", "hm", "hmm?", "mm", "mhm", "er", "erm", "ah", "eh", "oh", "huh", "uh, um"):
        ignored, reason = _is_ignorable_silent_transcript(filler, language="en")
        assert ignored is True and reason == "filler", (filler, ignored, reason)

    for cmd in ("back", "forward", "stop", "pause", "resume", "yes", "no", "close",
                "clear", "scroll", "up", "down", "cancel", "done", "okay", "ok", "zoom"):
        ignored, reason = _is_ignorable_silent_transcript(cmd, language="en")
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

    # Exact-utterance matching only: phrases embedded in real requests are NEVER dropped.
    assert _is_ignorable_silent_transcript("Translate 'thanks for watching' into Spanish", language="en") == (False, None)
    assert _is_ignorable_silent_transcript("Open amara.org in Chrome", language="en") == (False, None)
    assert _is_ignorable_silent_transcript("What does 'dia duit' mean in English?", language="en") == (False, None)

    # Non-English language configs are never blocked by English fillers or English/Irish/Welsh hallucination lists.
    assert _is_ignorable_silent_transcript("Bhuel, cad is féidir liom cabhrú leat?", language="ga") == (False, None)
    assert _is_ignorable_silent_transcript("Diolch yn fawr", language="cy") == (False, None)
    assert _is_ignorable_silent_transcript("Thanks for watching!", language="es") == (False, None)
    assert _is_ignorable_silent_transcript("er", language="de") == (False, None)
    assert _is_ignorable_silent_transcript("uh", language="ja") == (False, None)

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
    assert "pauses unfinished work" in ACTION_DEFINITIONS["call.end"][0].lower() or "pause unfinished work" in ACTION_DEFINITIONS["call.end"][0].lower()
    service.dispatch = AsyncMock(return_value={"accepted": True, "result": {"state": "paused", "completed": True}})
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
    for term in ("desktop.displays", "desktop.observe", "accessibility: false", "browser.observe",
                 "other display", "second monitor", "display 2", "display_id", "displayID",
                 "high-contrast", "source URLs", "marker", "clipboard_read", "user takeover"):
        assert term in delegated_prompt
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
    assert end_body["pauseStatus"] == "paused"
    assert call.closed is True and socket.closed is True
    service.dispatch.assert_awaited_once_with(
        "conversation.pause",
        {"sessionId": "main", "generationId": "gen-active-1", "interruptionRevision": 4},
        origin="ui",
        command_id=f"voice-hangup-pause:{call_id}:gen-active-1",
    )

    # Hangup-pause notice uses dedicated voice-pause-* ID (never overwriting voice-reply-*).
    pause_upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(pause_upserts) == 1
    assert pause_upserts[0]["id"] == "voice-pause-main"
    assert pause_upserts[0]["kind"]["text"] == "Paused — call ended. Resume anytime in Amplifier."
    assert "next call" not in pause_upserts[0]["kind"]["text"]
    jsonschema_validate(pause_upserts[0], INK_DEFINITIONS["ink.upsert"][1])

    # When the in-flight Silent reply completes AFTER call end, its durable platter STILL lands on screen
    # under voice-reply-main, preserving the separate pause platter.
    service.result.set()
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    all_upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(all_upserts) == 2
    final_platter = all_upserts[-1]
    assert final_platter["id"] == "voice-reply-main"
    assert final_platter["kind"] == {"type": "callout", "text": "Verified work result"}
    assert final_platter["bounds"]["y"] < pause_upserts[0]["bounds"]["y"]
    jsonschema_validate(final_platter, INK_DEFINITIONS["ink.upsert"][1])
    assert not any(action == "ink.status" for action, _ in service.ink_overlay.calls)


@pytest.mark.parametrize(
    "dispatch_outcome,expected_status,expected_paused,expected_continues,expected_title",
    [
        ({"accepted": True, "result": {"state": "requested", "completed": False}}, "requested", False, True, "Pause requested"),
        ({"accepted": True, "result": {"state": "pausing", "completed": False}}, "requested", False, True, "Pause requested"),
        ({"accepted": True, "result": {"state": "unknown", "completed": False}}, "unknown", False, True, "Pause unconfirmed"),
        (RuntimeError("pause transport down"), "failed", False, True, "Pause unconfirmed"),
    ],
)
async def test_at1_hangup_pause_reports_truthful_non_paused_states(
    fast_voice_http, dispatch_outcome, expected_status, expected_paused, expected_continues, expected_title
):
    client, manager, _, service = fast_voice_http
    if isinstance(dispatch_outcome, BaseException):
        service.dispatch = AsyncMock(side_effect=dispatch_outcome)
    else:
        service.dispatch = AsyncMock(return_value=dispatch_outcome)
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    service.state["sessions"][0].update(
        status="working",
        interruptionRevision=3,
        collaborationGeneration={"id": "gen-unconfirmed", "interruptionRevision": 3},
    )

    end_resp = await client.post("/api/voice/end", json={"id": call_id})
    assert end_resp.status == 200
    end_body = await end_resp.json()
    assert end_body["pauseStatus"] == expected_status
    assert end_body["workPaused"] is expected_paused
    assert end_body["workContinues"] is expected_continues

    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 1
    assert upserts[0]["id"] == "voice-pause-main"
    assert expected_title in upserts[0]["kind"]["text"]
    assert "Paused — call ended." not in upserts[0]["kind"]["text"]


async def test_at1_hangup_dispatches_pause_immediately_before_slow_network_close(fast_voice_http):
    client, manager, _, service = fast_voice_http
    pause_dispatched = asyncio.Event()
    hangup_saw_pause_on_entry = False

    async def pause_dispatch(action, args, **kwargs):
        pause_dispatched.set()
        await asyncio.sleep(0)
        return {"accepted": True, "result": {"state": "paused", "completed": True}}

    service.dispatch = pause_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    service.state["sessions"][0].update(
        status="working",
        interruptionRevision=1,
        collaborationGeneration={"id": "gen-immediate", "interruptionRevision": 1},
    )

    async def slow_hangup(method, path, **kwargs):
        nonlocal hangup_saw_pause_on_entry
        # Synchronously verify conversation.pause has ALREADY begun BEFORE network teardown starts.
        hangup_saw_pause_on_entry = pause_dispatched.is_set()
        return ({}, "", {})

    manager.request = slow_hangup
    end_resp = await client.post("/api/voice/end", json={"id": call_id})
    assert end_resp.status == 200
    body = await end_resp.json()
    assert hangup_saw_pause_on_entry is True
    assert body["pauseStatus"] == "paused"
    assert body["workPaused"] is True
    assert body["workContinues"] is False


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

    # Bare "no", polite/casual phrases, and conversational corrections must not falsely trigger reflexes/corrections.
    assert match_reflex("No") is None
    assert match_reflex("Actually, no, summarize the second listing instead") is None
    assert is_correction_utterance("Actually, no, summarize the second listing instead") is True
    for polite in (
        "no, thanks",
        "no thanks",
        "No, thank you",
        "no worries",
        "no problem",
        "ok, no thanks",
        "yeah, no worries at all",
    ):
        assert is_correction_utterance(polite) is False, polite
        assert match_reflex(polite) is None, polite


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
        reach_args = args.get("arguments") or {}
        if reach_args.get("method") == "desktop.displays":
            return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps([
                {"display_id": 1, "frame": {"x": 0, "y": 0, "width": 1728, "height": 1117}, "is_main": True},
            ])}]}}
        params = reach_args.get("params") or {}
        expr = (params.get("params") or {}).get("expression", "")
        if "top: 0" in expr:
            first_scroll_started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                first_scroll_cancelled = True
                raise
        return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "result": {"status": "completed", "result": {"type": "object", "value": {"scrollY": 3200, "maxScrollY": 3200}}}
        })}]}}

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

    # 2. Spoken mid-flight correction arrives -> cancels upward scroll and scrolls to bottom via verified eval.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-corr-2",
        "transcript": "Actually, no, scroll back to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert first_scroll_cancelled is True
    assert service.calls == []
    eval_calls = [
        (c[1].get("arguments") or {}).get("params") or {}
        for c in service.computers.calls
        if c[0] == "computers.call" and (c[1].get("arguments") or {}).get("method") == "browser.action"
    ]
    assert len(eval_calls) == 2
    assert all(p["action"] == "eval" for p in eval_calls)
    assert "top: 0" in eval_calls[0]["params"]["expression"]
    assert "top: max" in eval_calls[1]["params"]["expression"]

    # Durable platter confirms the verified correction and anchors to real display geometry.
    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 1
    assert upserts[0]["id"] == "voice-reply-main"
    assert upserts[0]["anchor"] == {"type": "display", "displayID": 1}
    assert "Correction received" in upserts[0]["kind"]["text"]
    assert "Scrolled to bottom." in upserts[0]["kind"]["text"]
    jsonschema_validate(upserts[0], INK_DEFINITIONS["ink.upsert"][1])

    # Cancelled reflex recorded a terminal voice.copilot reflex_cancelled timing mark.
    cancelled_ops = [
        t["operation"] for t in service.performance_diagnostics.runtime_timings
        if t["kind"] == "voice.copilot" and t["operation"] == "reflex_cancelled"
    ]
    assert len(cancelled_ops) == 1


async def test_at2_browser_edge_scroll_unverified_and_desktop_edge_scroll_truthful(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 66, "window_id": 11, "active": True, "last_accessed": 500.0,
    }
    # Browser eval reports scrollY did NOT reach bottom (e.g. inner scrollable container).
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "result": {"status": "completed", "result": {"scrollY": 400, "maxScrollY": 2500}}
        })}]}},
    ]
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-unverified-bottom",
        "transcript": "Scroll all the way to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    reflex_msgs = [m for m in service.state["sessions"][0]["messages"] if m.get("source") == "voice_reflex"]
    assert len(reflex_msgs) == 1
    assert reflex_msgs[0]["text"] == "Scrolled toward bottom."
    assert reflex_msgs[0]["voiceReflex"]["outcome"] == "unverified"

    # Desktop target (no browser tabs, foreground native window): sends safe Home/End keys (never cmd+up/cmd+down).
    reset_session_reflex_state("main")
    service.computers.calls.clear()
    service.computers.responses = [
        {"accepted": True, "result": {"targets": []}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "available": True,
            "target": {"kind": "window", "id": "win-notes-1", "title": "Notes", "app": "Notes"},
        })}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
        {"accepted": True, "result": {"targets": []}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "available": True,
            "target": {"kind": "window", "id": "win-notes-1", "title": "Notes", "app": "Notes"},
        })}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-desktop-top",
        "transcript": "Scroll all the way to the top",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-desktop-bottom",
        "transcript": "Scroll all the way to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    desktop_calls = [
        c[1]["arguments"] for c in service.computers.calls
        if c[0] == "computers.call" and c[1]["arguments"]["method"] == "desktop.action"
    ]
    assert len(desktop_calls) == 2
    assert desktop_calls[0]["params"]["action"] == "keys"
    assert desktop_calls[0]["params"]["params"] == {"keys": "home"}
    assert desktop_calls[0]["params"]["target"] == "win-notes-1"
    assert desktop_calls[1]["params"]["action"] == "keys"
    assert desktop_calls[1]["params"]["params"] == {"keys": "end"}
    reflex_msgs = [m for m in service.state["sessions"][0]["messages"] if m.get("source") == "voice_reflex"]
    assert reflex_msgs[-2]["text"] == "Sent scroll to top."
    assert reflex_msgs[-2]["voiceReflex"]["outcome"] == "sent"
    assert reflex_msgs[-1]["text"] == "Sent scroll to bottom."
    assert reflex_msgs[-1]["voiceReflex"]["outcome"] == "sent"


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
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "result": {"status": "completed", "result": {"scrollY": 1800, "maxScrollY": 1800}}
        })}]}},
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
    browser_calls = [
        c[1]["arguments"]["params"]
        for c in service.computers.calls
        if c[0] == "computers.call" and c[1]["arguments"]["method"] == "browser.action"
    ]
    assert len(browser_calls) == 1
    assert browser_calls[0]["action"] == "eval"
    assert "window.scrollTo" in browser_calls[0]["params"]["expression"]
    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 1 and "Correction received" in upserts[0]["kind"]["text"]


async def test_overlapping_reflexes_all_cancel_and_pre_mutation_fence_blocks_stale_ink_clear(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 44, "window_id": 9, "active": True, "last_accessed": 500.0,
    }
    started = [asyncio.Event(), asyncio.Event()]
    cancelled = [False, False]
    call_idx = 0

    async def overlapping_dispatch(action, args, origin, caller=None, command_id=None):
        nonlocal call_idx
        service.computers.calls.append((action, args, origin, caller, command_id))
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        if (args.get("arguments") or {}).get("method") == "desktop.displays":
            return {"accepted": True, "result": {"content": [{"type": "text", "text": "[]"}]}}
        idx = call_idx
        call_idx += 1
        if idx < 2:
            started[idx].set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled[idx] = True
                raise
        return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}}

    service.computers.dispatch = overlapping_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    # Launch two overlapping reflexes simultaneously.
    await call.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "ov-1", "transcript": "Scroll down"})
    await asyncio.wait_for(started[0].wait(), timeout=2.0)
    await call.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "ov-2", "transcript": "Scroll up"})
    await asyncio.wait_for(started[1].wait(), timeout=2.0)
    assert len(call._active_reflex_tasks) == 2

    # Correction cancels ALL overlapping reflex tasks (both ov-1 and ov-2).
    await call.handle({"type": "conversation.item.input_audio_transcription.completed", "item_id": "ov-3", "transcript": "Actually, no, go back"})
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert cancelled == [True, True]
    cancelled_timings = [
        t for t in service.performance_diagnostics.runtime_timings
        if t["kind"] == "voice.copilot" and t["operation"] == "reflex_cancelled"
    ]
    assert len(cancelled_timings) == 2

    # Pre-mutation stale fence: if cancel_check is True before ink.clear, ink.clear NEVER runs.
    from amplifier_web.voice_reflex import try_execute_reflex

    service.ink_overlay.calls.clear()
    stale = {"flag": False}
    orig_admit = service.db

    class BumpOnSelect:
        def execute(self, sql, params=()):
            if "INSERT INTO commands" in sql:
                stale["flag"] = True
            return orig_admit.execute(sql, params)

        def commit(self):
            return orig_admit.commit()

    service.db = BumpOnSelect()
    try:
        with pytest.raises(asyncio.CancelledError):
            await try_execute_reflex(
                service, "main", "Clear ink",
                command_id="voice:stale-ink-clear",
                cancel_check=lambda: stale["flag"],
            )
    finally:
        service.db = orig_admit

    assert not any(action == "ink.clear" for action, _ in service.ink_overlay.calls)
    row = service.db.execute("SELECT receipt FROM commands WHERE id=?", ("voice:stale-ink-clear",)).fetchone()
    assert row is not None and json.loads(row[0])["outcome"] == "cancelled"


async def test_silent_platter_resolves_real_multi_display_geometry_and_keeps_pause_separate(fast_voice_http):
    client, manager, _, service = fast_voice_http
    displays = [
        {"display_id": 1, "frame": {"x": 0, "y": 0, "width": 1728, "height": 1117}, "is_main": True},
        {"display_id": 2, "frame": {"x": 1728, "y": 0, "width": 2560, "height": 1440}, "is_main": False},
    ]
    fg = {
        "available": True,
        "target": {"kind": "window", "id": "win-ext", "title": "Safari"},
        "geometry": {"x": 1900, "y": 100, "width": 1200, "height": 900},
    }

    async def display_dispatch(action, args, origin, caller=None, command_id=None):
        service.computers.calls.append((action, args, origin, caller, command_id))
        method = (args.get("arguments") or {}).get("method")
        if method == "desktop.displays":
            return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps(displays)}]}}
        if method == "desktop.foreground":
            return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps(fg)}]}}
        return {"accepted": True, "result": {"content": [{"type": "text", "text": "{}"}]}}

    service.computers.dispatch = display_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call._surface_silent_platter("Best listing: Atlanta $11,975", level="info")
    await call._surface_silent_platter("Paused — call ended.", level="attention", title="Paused", platter_id="voice-pause-main")

    upserts = [args for action, args in service.ink_overlay.calls if action == "ink.upsert"]
    assert len(upserts) == 2
    reply_platter, pause_platter = upserts[0], upserts[1]
    assert reply_platter["id"] == "voice-reply-main"
    assert pause_platter["id"] == "voice-pause-main"
    # Anchored to active secondary display 2 using display-local coordinates (0..2560, NOT global 1728 + ...).
    assert reply_platter["anchor"] == {"type": "display", "displayID": 2}
    assert pause_platter["anchor"] == {"type": "display", "displayID": 2}
    assert reply_platter["bounds"]["x"] == 2560.0 - 380.0 - 24.0
    assert reply_platter["bounds"]["y"] == 88.0
    assert pause_platter["bounds"]["x"] == reply_platter["bounds"]["x"]
    # Pause platter is offset cleanly below reply platter so both remain simultaneously visible.
    assert pause_platter["bounds"]["y"] >= 248.0
    assert pause_platter["bounds"]["y"] >= reply_platter["bounds"]["y"] + reply_platter["bounds"]["height"]
    jsonschema_validate(reply_platter, INK_DEFINITIONS["ink.upsert"][1])
    jsonschema_validate(pause_platter, INK_DEFINITIONS["ink.upsert"][1])


async def test_desktop_scroll_passes_window_center_and_escalates_when_geometry_missing(fast_voice_http):
    client, manager, _, service = fast_voice_http
    service.result.set()
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    # 1. Foreground desktop window WITH geometry -> passes window-local center (width/2, height/2).
    service.computers.responses = [
        {"accepted": True, "result": {"targets": []}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "available": True,
            "target": {"kind": "window", "id": "win-doc-1", "title": "Draft", "app": "TextEdit"},
            "geometry": {"x": 200, "y": 100, "width": 1200, "height": 800},
        })}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}},
    ]
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-desk-center",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    scroll_call = next(
        c[1]["arguments"]["params"] for c in service.computers.calls
        if c[0] == "computers.call" and c[1]["arguments"]["method"] == "desktop.action"
    )
    assert scroll_call["action"] == "scroll"
    assert scroll_call["params"] == {"x": 600.0, "y": 400.0, "delta_y": 600, "unit": "pixels"}

    # 2. Foreground desktop window WITHOUT geometry -> escalates cleanly to Amplifier with zero DB collision.
    reset_session_reflex_state("main")
    service.computers.calls.clear()
    service.computers.responses = [
        {"accepted": True, "result": {"targets": []}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "available": True,
            "target": {"kind": "window", "id": "win-nogeom", "title": "Mystery", "app": "Mystery"},
        })}]}},
    ]
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-desk-nogeom",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert not any(
        c[0] == "computers.call" and (c[1].get("arguments") or {}).get("method") == "desktop.action"
        for c in service.computers.calls
    )
    assert len(service.calls) == 1


async def test_browser_edge_scroll_inner_container_max_scroll_zero_escalates_cleanly(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 71, "window_id": 14, "active": True, "last_accessed": 500.0,
    }
    service.computers.responses = [
        {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}},
        {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "result": {"status": "completed", "result": {"scrollY": 0, "maxScrollY": 0}}
        })}]}},
    ]
    service.result.set()
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-inner-scroll",
        "transcript": "Scroll all the way to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # Must NOT falsely claim "Scrolled to bottom." and must escalate cleanly to Amplifier.
    reflex_msgs = [m for m in service.state["sessions"][0]["messages"] if m.get("source") == "voice_reflex"]
    assert reflex_msgs == []
    assert len(service.calls) == 1
    assert "Scroll all the way to the bottom" in service.calls[0][0]


async def test_cancelled_reflex_marks_user_bubble_handled_so_spoken_reference_never_replays(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 91, "window_id": 17, "active": True, "last_accessed": 500.0,
    }
    started = asyncio.Event()

    async def slow_first_dispatch(action, args, origin, caller=None, command_id=None):
        service.computers.calls.append((action, args, origin, caller, command_id))
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        if (args.get("arguments") or {}).get("method") == "desktop.displays":
            return {"accepted": True, "result": {"content": [{"type": "text", "text": "[]"}]}}
        expr = (((args.get("arguments") or {}).get("params") or {}).get("params") or {}).get("expression", "")
        if "top: 0" in expr:
            started.set()
            await asyncio.sleep(10)
        return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({
            "result": {"status": "completed", "result": {"scrollY": 2400, "maxScrollY": 2400}}
        })}]}}

    service.computers.dispatch = slow_first_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    # Seed user transcript rows as AppService.record_voice_transcript creates them.
    service.state["sessions"][0]["messages"].extend([
        {"role": "user", "text": "Scroll all the way to the top", "via": "call", "voiceId": call.id, "voiceItemId": "u-top"},
        {"role": "user", "text": "Actually, no, scroll back to the bottom", "via": "call", "voiceId": call.id, "voiceItemId": "u-bot"},
    ])
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "u-top",
        "transcript": "Scroll all the way to the top",
    })
    await asyncio.wait_for(started.wait(), timeout=2.0)
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "u-bot",
        "transcript": "Actually, no, scroll back to the bottom",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # Cancelled reflex row MUST be marked voiceReflexHandled=True with a cancelled receipt so spoken_reference excludes it.
    top_user_row = next(m for m in service.state["sessions"][0]["messages"] if m.get("voiceItemId") == "u-top")
    assert top_user_row.get("voiceReflexHandled") is True
    cancelled_receipts = [
        m for m in service.state["sessions"][0]["messages"]
        if m.get("source") == "voice_reflex" and (m.get("voiceReflex") or {}).get("outcome") == "cancelled"
    ]
    assert len(cancelled_receipts) == 1
    assert spoken_reference(service.state["sessions"][0], set()) == []


async def test_completed_reflex_keeps_bookkeeping_when_generation_bumps_after_finish(fast_voice_http):
    client, manager, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 92, "window_id": 18, "active": True, "last_accessed": 500.0,
    }
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    async def bump_after_action(action, args, origin, caller=None, command_id=None):
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        # Simulate another utterance bumping generation right as this completed action returns.
        call._reflex_generation += 1
        return {"accepted": True, "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]}}

    service.computers.dispatch = bump_after_action
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "u-done-race",
        "transcript": "Scroll down",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.request_revision == 1
    assert any(k.endswith(":silent-u-done-race:reflex") for k in call.input_revisions)
    ops = [t["operation"] for t in service.performance_diagnostics.runtime_timings if t["kind"] == "voice.copilot"]
    assert "reflex_ok" in ops
    assert "reflex_cancelled" not in ops


async def test_passive_disconnect_host_shutdown_and_pause_timeout_boundaries(fast_voice_http, monkeypatch):
    import amplifier_web.voice as voice_mod

    client, manager, _, service = fast_voice_http
    service.dispatch = AsyncMock(return_value={"accepted": True, "result": {"state": "paused", "completed": True}})

    # 1. Passive provider-initiated session.closed must NOT pause active work.
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call1 = manager.call
    service.state["sessions"][0].update(
        status="working",
        interruptionRevision=2,
        collaborationGeneration={"id": "gen-passive", "interruptionRevision": 2},
    )
    await call1.handle({"type": "session.closed", "usage": {}})
    if call1.tasks:
        await asyncio.gather(*list(call1.tasks))
    assert call1.closed is True
    assert call1.close_result["pauseStatus"] == "idle"
    service.dispatch.assert_not_awaited()

    # 2. Host shutdown (manager.close()) must NOT pause active work.
    resp2 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp2.status == 200
    call2 = manager.call
    await manager.close()
    assert call2.closed is True
    assert call2.close_result["pauseStatus"] == "idle"
    service.dispatch.assert_not_awaited()

    # 3. Stalled conversation.pause is bounded by timeout and never deadlocks voice.lock.
    monkeypatch.setattr(voice_mod, "_HANGUP_PAUSE_TIMEOUT_SECONDS", 0.05)

    async def stalled_pause(*args, **kwargs):
        await asyncio.sleep(10)

    service.dispatch = stalled_pause
    resp3 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp3.status == 200
    call_id3 = (await resp3.json())["id"]
    end_resp = await client.post("/api/voice/end", json={"id": call_id3})
    assert end_resp.status == 200
    body3 = await end_resp.json()
    assert body3["closed"] is True
    assert body3["pauseStatus"] == "unknown"
    assert body3["workPaused"] is False
    assert not manager.lock.locked()


async def test_hangup_pause_preserves_caller_authority_and_skips_agents_own_call_end_turn(fast_voice_http):
    client, manager, _, service = fast_voice_http
    service.dispatch = AsyncMock(return_value={"accepted": True, "result": {"state": "paused", "completed": True}})

    # 1. Agent ending call on its OWN session never pauses its own turn.
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    service.state["sessions"][0].update(
        status="working",
        interruptionRevision=1,
        collaborationGeneration={"id": "gen-agent-self", "interruptionRevision": 1},
    )
    res_self = await manager.end(call_id, pause_origin="agent", pause_caller="main")
    assert res_self["pauseStatus"] == "idle"
    service.dispatch.assert_not_awaited()

    # 2. Non-UI caller on another session preserves origin & caller (never spoofs origin="ui").
    resp2 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp2.status == 200
    call_id2 = (await resp2.json())["id"]
    res_other = await manager.end(call_id2, pause_origin="agent", pause_caller="other-session")
    assert res_other["pauseStatus"] == "paused"
    service.dispatch.assert_awaited_once_with(
        "conversation.pause",
        {"sessionId": "main", "generationId": "gen-agent-self", "interruptionRevision": 1},
        origin="agent",
        caller_session_id="other-session",
        command_id=f"voice-hangup-pause:{call_id2}:gen-agent-self",
    )

    # 3. AppService._end_call forwards caller authority and sets pause_active_work=False for agent self-hangup.
    from amplifier_web.service import AppService

    service.dispatch.reset_mock()
    resp3 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp3.status == 200
    call3 = manager.call
    await AppService._end_call(service, call3, origin="agent", caller="main")
    assert call3.closed is True and call3.close_result["pauseStatus"] == "idle"
    service.dispatch.assert_not_awaited()


async def test_tracked_reflex_cancellation_works_across_spoken_realtime_and_live_paths(fast_voice_http):
    client, manager, socket, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 95, "window_id": 21, "active": True, "last_accessed": 500.0,
    }
    started = asyncio.Event()
    cancelled_flag = False

    async def slow_scroll_dispatch(action, args, origin, caller=None, command_id=None):
        nonlocal cancelled_flag
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_flag = True
            raise

    service.computers.dispatch = slow_scroll_dispatch

    # 1. Spoken Realtime path (realtime_tool) registers in _active_reflex_tasks and cancels on hangup.
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "realtime", "replyMode": "spoken"})
    assert resp.status == 200
    call = manager.call
    await call.handle({
        "type": "response.function_call_arguments.done",
        "call_id": "fn-scroll-1",
        "name": "amplifier_delegate",
        "arguments": json.dumps({"text": "Scroll down"}),
    })
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(call._active_reflex_tasks) == 1
    await call.close(pause_active_work=False)
    if call.tasks:
        await asyncio.gather(*list(call.tasks))
    assert cancelled_flag is True
    assert any(
        t["kind"] == "voice.copilot" and t["operation"] == "reflex_cancelled"
        for t in service.performance_diagnostics.runtime_timings
    )

    # 2. Live path (delegate_live) registers in _active_reflex_tasks and cancels on hangup.
    started.clear()
    cancelled_flag = False
    service.performance_diagnostics.runtime_timings.clear()
    resp2 = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "live"})
    assert resp2.status == 200
    live_call = manager.call
    await live_call.record("user", "Scroll down", "live-u1")
    live_call.background(live_call.delegate_live("live-d1"))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    assert len(live_call._active_reflex_tasks) == 1
    await live_call.close(pause_active_work=False)
    if live_call.tasks:
        await asyncio.gather(*list(live_call.tasks))
    assert cancelled_flag is True
    assert any(
        t["kind"] == "voice.copilot" and t["operation"] == "reflex_cancelled"
        for t in service.performance_diagnostics.runtime_timings
    )


async def test_real_app_service_dispatch_call_end_forwards_caller_session_id(tmp_path):
    """Real AppService.dispatch('call.end', ...) must forward caller_session_id without NameError."""
    from amplifier_web.service import AppService

    service = AppService(data_dir=tmp_path / "data", workspace=tmp_path)
    try:
        session_id = service.state["selectedSessionId"]
        ended: list[dict] = []
        ended_ev = asyncio.Event()

        class FakeVoiceService:
            def __init__(self):
                self.call = SimpleNamespace(
                    id="rtc-live-1", attempt_id="att-1", session_id=session_id, closed=False
                )

            async def end(self, identity=None, *, attempt_id=None, expected_call=None, pause_active_work=True, pause_origin="ui", pause_caller=None):
                ended.append({
                    "identity": identity,
                    "expected_call": expected_call,
                    "pause_active_work": pause_active_work,
                    "pause_origin": pause_origin,
                    "pause_caller": pause_caller,
                })
                ended_ev.set()
                return {"closed": True, "finalized": True, "workPaused": False, "workContinues": True, "pauseStatus": "idle"}

        service.voice_service = FakeVoiceService()
        service.state["voice"] = {"status": "connected", "id": "rtc-live-1", "attemptId": "att-1", "sessionId": session_id}

        res = await service.dispatch(
            "call.end",
            {"callId": "rtc-live-1"},
            origin="agent",
            caller_session_id=session_id,
        )
        assert res["accepted"] is True
        await asyncio.wait_for(ended_ev.wait(), timeout=2.0)
        assert len(ended) == 1
        assert ended[0]["identity"] == "rtc-live-1"
        assert ended[0]["pause_active_work"] is False
        assert ended[0]["pause_origin"] == "agent"
        assert ended[0]["pause_caller"] == session_id
    finally:
        await service.close()


async def test_completed_reflex_receipt_persists_when_cancelled_awaiting_service_lock(fast_voice_http):
    """Once a reflex action completes, late cancellation while awaiting service.lock must not drop receipts."""
    from amplifier_web.voice_reflex import try_execute_reflex

    _, _, _, service = fast_voice_http
    active_tab = {
        "kind": "browser", "route": "browser_extension", "profile_id": "p1",
        "connection_id": "c1", "tab_id": 77, "window_id": 9, "active": True, "last_accessed": 500.0,
    }
    service.state["sessions"][0]["messages"].append({
        "id": "msg-spoken-1",
        "role": "user",
        "content": "Scroll down",
        "voiceItemId": "item-77",
        "source": "voice_transcript",
    })

    # Hold service.lock right after action dispatch completes so receipt persistence blocks on it.
    action_dispatched = asyncio.Event()

    async def locking_dispatch(action, args, origin, caller=None, command_id=None):
        if action == "computers.targets":
            return {"accepted": True, "result": {"targets": [{"kind": "browser", "target": active_tab}]}}
        await service.lock.acquire()
        action_dispatched.set()
        return {"accepted": True, "result": {"result": {"status": "completed"}}}

    service.computers.dispatch = locking_dispatch

    task = asyncio.create_task(
        try_execute_reflex(
            service,
            "main",
            "Scroll down",
            command_id="voice:rtc-1:silent-item-77:reflex",
            voice_id="rtc-1",
            spoken_item_id="item-77",
        )
    )
    await asyncio.wait_for(action_dispatched.wait(), timeout=2.0)
    await asyncio.sleep(0)  # Let try_execute_reflex enter _persist_completed and wait on service.lock.
    task.cancel()
    await asyncio.sleep(0)
    service.lock.release()
    result = await asyncio.wait_for(task, timeout=2.0)
    assert result is not None and result.handled is True and result.outcome == "verified"
    # Both receipt and voiceReflexHandled must survive the late cancellation.
    assert service.state["sessions"][0]["messages"][0].get("voiceReflexHandled") is True
    assert any(
        m.get("source") == "voice_reflex" and m.get("inputId") == "voice:rtc-1:silent-item-77:reflex"
        for m in service.state["sessions"][0]["messages"]
    )
