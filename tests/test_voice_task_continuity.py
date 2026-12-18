"""Tests for WP-B: spoken task continuity (pause / side-task / resume / cancel-discard),
safe inline side-task evaluation, and persistent on-screen task-status platters.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from jsonschema import validate as jsonschema_validate
import pytest

from amplifier_web.ink_overlay import _DEFINITIONS as INK_DEFINITIONS
from amplifier_web.performance_diagnostics import PerformanceDiagnostics
from amplifier_web.voice import setup_routes, spoken_reference
from amplifier_web.voice_continuity import (
    ContinuityIntent,
    classify_continuity_intent,
    evaluate_inline_side_task,
    format_task_status_platter,
)
from amplifier_web.voice_reflex import reset_session_reflex_state
from test_voice import Service, Socket


class FakeComputers:
    def __init__(self, *, responses=None):
        self.running: dict = {}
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
        return {
            "accepted": True,
            "effects": [],
            "result": {"content": [{"type": "text", "text": json.dumps({"result": {"status": "completed"}})}]},
        }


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
async def continuity_voice_http(aiohttp_client, tmp_path):
    reset_session_reflex_state()
    service = Service()
    service.data_dir, service.default_workspace = tmp_path / "app", tmp_path
    service.state["sessions"][0]["workspace"] = str(tmp_path)
    service._refresh_shared_preferences = lambda: None
    service.performance_diagnostics = PerformanceDiagnostics()
    service.ink_overlay = FakeInk()
    service.computers = FakeComputers()
    service.db = _make_memory_db()
    subscribers: set[asyncio.Queue] = set()

    def subscribe():
        q: asyncio.Queue = asyncio.Queue()
        subscribers.add(q)
        return q

    def unsubscribe(q):
        subscribers.discard(q)

    def push_snapshot():
        import copy
        snap = copy.deepcopy(service.state)
        for q in list(subscribers):
            q.put_nowait(snap)

    orig_record_transcript = service.record_voice_transcript

    async def record_voice_transcript(role, text, **kwargs):
        await orig_record_transcript(role, text, **kwargs)
        session = service.state["sessions"][0]
        session.setdefault("messages", []).append({
            "id": f"msg-{len(session['messages'])}",
            "role": role,
            "via": "call",
            "text": text,
            "voiceId": kwargs.get("voice_id") or "call-continuity",
            "voiceItemId": kwargs.get("item_id"),
        })

    service.subscribe = subscribe
    service.unsubscribe = unsubscribe
    service.push_snapshot = push_snapshot
    service.record_voice_transcript = record_voice_transcript
    app = web.Application()
    app["service"] = service
    manager = service.voice_service = setup_routes(app)
    socket = Socket()
    manager.api_key, manager.owns_http = "fixture-key", False
    manager.http = SimpleNamespace(ws_connect=AsyncMock(return_value=socket))
    manager.request = AsyncMock(return_value=(
        {"session": {"id": "call-continuity"}, "transport": {"sdp": "answer"}},
        "answer",
        {"Location": "/v1/realtime/calls/call-continuity"},
    ))
    client = await aiohttp_client(app)
    yield client, manager, socket, service
    if manager.call:
        manager.call.final.set()
        if not manager.call.closed:
            await manager.call.close(pause_active_work=False)
    service.db.close()
    reset_session_reflex_state()


# ---------------------------------------------------------------------------
# Unit tests: classify_continuity_intent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "utterance,expected",
    [
        ("pause", ContinuityIntent(kind="pause")),
        ("pause that", ContinuityIntent(kind="pause")),
        ("pause it", ContinuityIntent(kind="pause")),
        ("pause this", ContinuityIntent(kind="pause")),
        ("pause the task", ContinuityIntent(kind="pause")),
        ("pause the run", ContinuityIntent(kind="pause")),
        ("pause work", ContinuityIntent(kind="pause")),
        ("hold that", ContinuityIntent(kind="pause")),
        ("put that on hold please.", ContinuityIntent(kind="pause")),
        ("Actually, pause that.", ContinuityIntent(kind="pause", correction=True)),
        (
            "Actually, no, pause that. Calculate 12,000 × 0.9",
            ContinuityIntent(kind="pause", side_task="Calculate 12,000 × 0.9", correction=True),
        ),
        (
            "Actually, pause that. Calculate 12,000 times 0.9",
            ContinuityIntent(kind="pause", side_task="Calculate 12,000 times 0.9", correction=True),
        ),
        (
            "pause that, what's 15% of 240?",
            ContinuityIntent(kind="pause", side_task="what's 15% of 240?"),
        ),
        (
            "pause and calculate 12000 * 0.9",
            ContinuityIntent(kind="pause", side_task="calculate 12000 * 0.9"),
        ),
        (
            "pause, tell me what 12,000 × 0.9 is",
            ContinuityIntent(kind="pause", side_task="tell me what 12,000 × 0.9 is"),
        ),
        ("resume", ContinuityIntent(kind="resume")),
        ("resume that", ContinuityIntent(kind="resume")),
        ("resume it", ContinuityIntent(kind="resume")),
        ("resume the task", ContinuityIntent(kind="resume")),
        ("unpause", ContinuityIntent(kind="resume")),
        ("continue", ContinuityIntent(kind="resume")),
        ("continue that", ContinuityIntent(kind="resume")),
        ("keep going", ContinuityIntent(kind="resume")),
        ("carry on", ContinuityIntent(kind="resume")),
        ("pick back up", ContinuityIntent(kind="resume")),
        ("Go ahead and resume", ContinuityIntent(kind="resume")),
        ("OK, please resume the task.", ContinuityIntent(kind="resume")),
        ("cancel", ContinuityIntent(kind="cancel")),
        ("cancel that", ContinuityIntent(kind="cancel")),
        ("cancel it", ContinuityIntent(kind="cancel")),
        ("stop", ContinuityIntent(kind="cancel")),
        ("stop that", ContinuityIntent(kind="cancel")),
        ("stop it", ContinuityIntent(kind="cancel")),
        ("discard", ContinuityIntent(kind="cancel")),
        ("discard it", ContinuityIntent(kind="cancel")),
        ("discard that", ContinuityIntent(kind="cancel")),
        ("cancel that, discard it", ContinuityIntent(kind="cancel")),
        ("cancel and discard", ContinuityIntent(kind="cancel")),
        ("cancel and discard it", ContinuityIntent(kind="cancel")),
        ("never mind, stop", ContinuityIntent(kind="cancel", correction=True)),
        ("abort", ContinuityIntent(kind="cancel")),
        ("abort that", ContinuityIntent(kind="cancel")),
        ("scrap that", ContinuityIntent(kind="cancel")),
        (
            "cancel that, discard the TextEdit draft",
            ContinuityIntent(kind="cancel", discard_target="discard the TextEdit draft"),
        ),
        (
            "stop that and close TextEdit without saving",
            ContinuityIntent(kind="cancel", discard_target="close TextEdit without saving"),
        ),
    ],
)
def test_classify_continuity_intent_matches(utterance, expected):
    assert classify_continuity_intent(utterance) == expected


@pytest.mark.parametrize(
    "utterance",
    [
        "",
        "   ",
        "how do I pause a video?",
        "what does pause mean?",
        "can you explain pause and resume?",
        "pause the video",
        "pause spotify",
        "my resume",
        "review my resume",
        "update the resume",
        "continue to pinside.com",
        "continue reading this article",
        "no, thanks",
        "no worries",
        "no problem",
        "cancel my subscription",
        "cancel the meeting",
        "stop by the store",
        "never mind",
        "Draft a pinball inspection checklist in TextEdit",
    ],
)
def test_classify_continuity_intent_rejects_false_positives(utterance):
    assert classify_continuity_intent(utterance) is None


# ---------------------------------------------------------------------------
# Unit tests: evaluate_inline_side_task
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "text,expected_answer",
    [
        ("Calculate 12,000 times 0.9", "10,800"),
        ("Calculate 12,000 × 0.9", "10,800"),
        ("tell me what 12,000 × 0.9 is", "10,800"),
        ("calculate 12000 * 0.9", "10,800"),
        ("15% of 240", "36"),
        ("what's 15% of 240?", "36"),
        ("15 percent of 240", "36"),
        ("12,000 minus 10%", "10,800"),
        ("12,000 less 10 percent", "10,800"),
        ("12,000 plus 10%", "13,200"),
        ("10% off 12,000", "10,800"),
        ("(100 + 25) * 4", "500"),
        ("10800.25 + 0", "10,800.25"),
        ("100 divided by 4", "25"),
        ("2 to the power of 10", "1,024"),
    ],
)
def test_evaluate_inline_side_task_valid(text, expected_answer):
    res = evaluate_inline_side_task(text)
    assert res is not None
    assert res.answer == expected_answer
    assert expected_answer in res.summary
    assert "=" in res.summary


@pytest.mark.parametrize(
    "text",
    [
        "",
        "42",
        "-5",
        "10 / 0",
        "10 // 0",
        "10 % 0",
        "2 ** 1000",
        "9999999999 ** 2",
        "1 + " * 70 + "1",
        "__import__('os').system('echo pwned')",
        "draft a pinball inspection checklist",
        "what is the capital of France?",
        "10%",
    ],
)
def test_evaluate_inline_side_task_rejects_unsafe_or_non_math(text):
    assert evaluate_inline_side_task(text) is None


# ---------------------------------------------------------------------------
# Unit tests: format_task_status_platter
# ---------------------------------------------------------------------------

def test_format_task_status_platter_states():
    assert format_task_status_platter(None) is None
    assert format_task_status_platter({"id": "main", "status": "idle"}) is None
    assert format_task_status_platter({"id": "main", "status": "stopped"}) is None

    assert format_task_status_platter(
        {"id": "main", "status": "working", "activity": {"label": "Drafting checklist"}}
    ) == ("working", "Working: Drafting checklist")

    assert format_task_status_platter(
        {"id": "main", "status": "working", "workers": [{"id": "w1", "status": "running"}]}
    ) == ("working", "Working… · 1 worker")

    assert format_task_status_platter(
        {"id": "main", "status": "working", "executionSuspension": {"state": "pausing"}}
    ) == ("working", "Pausing task…")

    assert format_task_status_platter(
        {
            "id": "main",
            "status": "paused",
            "executionSuspension": {"state": "paused", "epoch": "ep-1"},
            "queuedMessages": {"status": "held", "items": [{"id": "q1"}, {"id": "q2"}]},
        }
    ) == ("attention", "Task paused — say 'resume' or 'cancel' · 2 held")

    assert format_task_status_platter(
        {"id": "main", "status": "paused", "executionSuspension": {"state": "resuming"}}
    ) == ("working", "Resuming task…")

    assert format_task_status_platter({"id": "main", "status": "stopping"}) == (
        "attention",
        "Stopping task…",
    )

    assert format_task_status_platter(
        {"id": "main", "status": "idle", "queuedMessages": {"status": "ready", "items": [{"id": "q1"}]}}
    ) == ("info", "1 queued message waiting")

    assert format_task_status_platter(
        {"id": "main", "status": "stopped", "queuedMessages": {"status": "held", "items": [{"id": "q1"}, {"id": "q2"}]}}
    ) == ("info", "2 queued messages held")


# ---------------------------------------------------------------------------
# Integration tests: Full AT-5 flow + Silent/Spoken continuity + observe sync
# ---------------------------------------------------------------------------

async def test_at5_full_silent_voice_pause_side_task_resume_cancel_flow(continuity_voice_http):
    client, manager, socket, service = continuity_voice_http
    dispatched: list[tuple[str, dict, dict]] = []
    session = service.state["sessions"][0]

    async def fake_dispatch(action, args, **kwargs):
        dispatched.append((action, dict(args), dict(kwargs)))
        if action == "conversation.pause":
            session["status"] = "paused"
            session["executionSuspension"] = {
                "state": "paused",
                "epoch": "ep-at5-1",
                "generationId": args["generationId"],
                "interruptionRevision": args["interruptionRevision"],
            }
            return {"accepted": True, "result": {"state": "paused", "completed": True, "epoch": "ep-at5-1"}}
        if action == "conversation.resume":
            session["status"] = "working"
            session["executionSuspension"] = {
                "state": "working",
                "epoch": args["epoch"],
                "generationId": "gen-pinball-1",
                "interruptionRevision": args["interruptionRevision"],
            }
            return {"accepted": True, "result": {"state": "working", "completed": True}}
        if action == "conversation.stop":
            session["status"] = "stopped"
            session.pop("executionSuspension", None)
            return {"accepted": True, "result": {"state": "stopped"}}
        raise AssertionError(f"Unexpected dispatch: {action}")

    service.dispatch = fake_dispatch

    # Connect Silent Realtime call.
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    # 1. Primary task active (Drafting pinball checklist in TextEdit).
    session.update(
        status="working",
        activity={"phase": "working", "label": "Drafting pinball checklist"},
        interruptionRevision=4,
        collaborationGeneration={"id": "gen-pinball-1", "interruptionRevision": 4},
    )
    await call._sync_task_status_platter()
    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert len(status_upserts) == 1
    assert "Working: Drafting pinball checklist" in status_upserts[0]["kind"]["text"]
    jsonschema_validate(status_upserts[0], INK_DEFINITIONS["ink.upsert"][1])

    # 2. Spoken compound pause + inline side-task calculation.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-pause-math",
        "transcript": "Actually, no, pause that. Calculate 12,000 times 0.9",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # Voice call remains live; primary task paused via exact conversation.pause args; no voice_delegate!
    assert call.closed is False and socket.closed is False
    assert service.calls == []
    assert len(dispatched) == 1
    assert dispatched[0][0] == "conversation.pause"
    assert dispatched[0][1] == {
        "sessionId": "main",
        "generationId": "gen-pinball-1",
        "interruptionRevision": 4,
    }
    assert dispatched[0][2]["origin"] == "ui"
    assert dispatched[0][2]["command_id"].startswith("voice-spoken-pause:")

    # Dedicated persistent side-task platter shows 10,800; task-status platter shows Paused.
    side_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-side-task-main"
    ]
    assert len(side_upserts) == 1
    assert "10,800" in side_upserts[0]["kind"]["text"]
    assert "12,000 × 0.9 = 10,800" in side_upserts[0]["kind"]["text"]
    jsonschema_validate(side_upserts[0], INK_DEFINITIONS["ink.upsert"][1])

    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert "Task paused" in status_upserts[-1]["kind"]["text"]
    # Side-task platter (right column) must not overlap top-left task-status platter.
    assert side_upserts[0]["bounds"]["x"] > status_upserts[-1]["bounds"]["x"] + status_upserts[-1]["bounds"]["width"]

    # Saved executionSuspension stays completely intact.
    assert session["executionSuspension"]["state"] == "paused"
    assert session["executionSuspension"]["epoch"] == "ep-at5-1"
    # User bubble marked handled so spoken_reference never replays it; continuity receipt excluded.
    user_bubble = next(m for m in session["messages"] if m.get("voiceItemId") == "item-pause-math")
    assert user_bubble.get("voiceReflexHandled") is True
    assert spoken_reference(session, set()) == []

    # 3. Follow-up calculation while already paused runs inline without calling voice_delegate.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-side-2",
        "transcript": "What's 15% of 240?",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert service.calls == []
    assert len(dispatched) == 1  # No redundant pause/resume call
    assert session["executionSuspension"]["state"] == "paused"
    assert session["executionSuspension"]["epoch"] == "ep-at5-1"
    side_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-side-task-main"
    ]
    assert len(side_upserts) == 2
    assert "36" in side_upserts[-1]["kind"]["text"]

    # 4. Spoken "Go ahead and resume" dispatches conversation.resume with exact epoch & revision.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-resume",
        "transcript": "Go ahead and resume",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False and socket.closed is False
    assert len(dispatched) == 2
    assert dispatched[1][0] == "conversation.resume"
    assert dispatched[1][1] == {
        "sessionId": "main",
        "epoch": "ep-at5-1",
        "interruptionRevision": 4,
    }
    assert dispatched[1][2]["command_id"].startswith("voice-spoken-resume:")
    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert "Working: Drafting pinball checklist" in status_upserts[-1]["kind"]["text"]

    # 5. Spoken "Cancel that, discard it" dispatches conversation.stop, keeps call live, clears status platter.
    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-cancel",
        "transcript": "Cancel that, discard it",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False and socket.closed is False
    assert service.calls == []
    assert len(dispatched) == 3
    assert dispatched[2][0] == "conversation.stop"
    assert dispatched[2][1] == {"sessionId": "main"}
    assert dispatched[2][2]["command_id"].startswith("voice-spoken-stop:")

    status_removes = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.remove" and args["id"] == "voice-task-status-main"
    ]
    assert len(status_removes) == 1
    reply_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-reply-main"
    ]
    assert any("Task stopped" in u["kind"]["text"] for u in reply_upserts)


async def test_spoken_cancel_with_explicit_discard_target_stops_then_delegates(continuity_voice_http):
    client, manager, socket, service = continuity_voice_http
    session = service.state["sessions"][0]
    order: list[str] = []

    async def fake_dispatch(action, args, **kwargs):
        order.append(action)
        if action == "conversation.stop":
            session["status"] = "stopped"
            session.pop("executionSuspension", None)
            return {"accepted": True, "result": {"state": "stopped"}}
        raise AssertionError(f"Unexpected dispatch: {action}")

    orig_delegate = service.voice_delegate

    async def tracked_delegate(text, **kwargs):
        order.append("voice_delegate")
        return await orig_delegate(text, **kwargs)

    service.dispatch = fake_dispatch
    service.voice_delegate = tracked_delegate
    service.result.set()

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call
    session.update(
        status="working",
        interruptionRevision=1,
        collaborationGeneration={"id": "gen-draft-1", "interruptionRevision": 1},
    )

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-cancel-discard",
        "transcript": "Cancel that, discard the TextEdit draft",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False and socket.closed is False
    assert order == ["conversation.stop", "voice_delegate"]
    assert len(service.calls) == 1
    assert "discard the TextEdit draft" in service.calls[0][0]


async def test_spoken_pause_with_non_deterministic_side_task_preserves_paused_work(continuity_voice_http):
    client, manager, _, service = continuity_voice_http
    session = service.state["sessions"][0]

    async def fake_dispatch(action, args, **kwargs):
        assert action == "conversation.pause"
        session["status"] = "paused"
        session["executionSuspension"] = {
            "state": "paused",
            "epoch": "ep-keep",
            "generationId": args["generationId"],
            "interruptionRevision": args["interruptionRevision"],
        }
        return {"accepted": True, "result": {"state": "paused", "completed": True}}

    service.dispatch = fake_dispatch

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call
    session.update(
        status="working",
        interruptionRevision=2,
        collaborationGeneration={"id": "gen-keep", "interruptionRevision": 2},
    )

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-pause-big",
        "transcript": "Pause that, write a three-page architecture memo",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False
    assert service.calls == []
    assert session["executionSuspension"]["state"] == "paused"
    reply_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-reply-main"
    ]
    assert reply_upserts and "resume" in reply_upserts[-1]["kind"]["text"].lower()


async def test_spoken_resume_when_nothing_paused_reports_truthfully(continuity_voice_http):
    client, manager, _, service = continuity_voice_http
    service.dispatch = AsyncMock()

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call = manager.call

    await call.handle({
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-resume-idle",
        "transcript": "Go ahead and resume",
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False
    service.dispatch.assert_not_awaited()
    assert service.calls == []
    reply_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-reply-main"
    ]
    assert reply_upserts and "Nothing is paused." in reply_upserts[-1]["kind"]["text"]


async def test_spoken_mode_realtime_tool_routes_pause_resume_cancel_keeping_call_live(continuity_voice_http):
    client, manager, socket, service = continuity_voice_http
    session = service.state["sessions"][0]
    dispatched: list[tuple[str, dict]] = []

    async def fake_dispatch(action, args, **kwargs):
        dispatched.append((action, dict(args)))
        if action == "conversation.pause":
            session["status"] = "paused"
            session["executionSuspension"] = {
                "state": "paused",
                "epoch": "ep-spoken-1",
                "generationId": args["generationId"],
                "interruptionRevision": args["interruptionRevision"],
            }
            return {"accepted": True, "result": {"state": "paused", "completed": True}}
        if action == "conversation.resume":
            session["status"] = "working"
            session["executionSuspension"]["state"] = "working"
            return {"accepted": True, "result": {"state": "working", "completed": True}}
        if action == "conversation.stop":
            session["status"] = "stopped"
            session.pop("executionSuspension", None)
            return {"accepted": True, "result": {"state": "stopped"}}
        raise AssertionError(f"Unexpected dispatch: {action}")

    service.dispatch = fake_dispatch

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "realtime", "replyMode": "spoken"})
    assert resp.status == 200
    call = manager.call
    session.update(
        status="working",
        interruptionRevision=5,
        collaborationGeneration={"id": "gen-spoken-1", "interruptionRevision": 5},
    )

    # 1. Pause + inline calculation via realtime_tool.
    await call.handle({
        "type": "response.function_call_arguments.done",
        "call_id": "fn-pause-1",
        "name": "amplifier_delegate",
        "arguments": json.dumps({"text": "Pause that. Calculate 12,000 times 0.9"}),
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # 2. Resume via realtime_tool.
    await call.handle({
        "type": "response.function_call_arguments.done",
        "call_id": "fn-resume-1",
        "name": "amplifier_delegate",
        "arguments": json.dumps({"text": "Go ahead and resume"}),
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    # 3. Cancel via realtime_tool.
    await call.handle({
        "type": "response.function_call_arguments.done",
        "call_id": "fn-cancel-1",
        "name": "amplifier_delegate",
        "arguments": json.dumps({"text": "Cancel that, discard it"}),
    })
    if call.tasks:
        await asyncio.gather(*list(call.tasks))

    assert call.closed is False and socket.closed is False
    assert service.calls == []
    assert [a for a, _ in dispatched] == ["conversation.pause", "conversation.resume", "conversation.stop"]
    assert dispatched[1][1] == {"sessionId": "main", "epoch": "ep-spoken-1", "interruptionRevision": 5}

    fn_outputs = [
        json.loads(ev["item"]["output"])
        for ev in socket.sent
        if ev.get("type") == "conversation.item.create"
        and ev.get("item", {}).get("type") == "function_call_output"
    ]
    assert any("10,800" in out.get("text", "") for out in fn_outputs)
    assert any(out.get("action") == "resume" and out.get("status") == "resumed" for out in fn_outputs)
    assert any(out.get("action") == "cancel" and out.get("status") == "stopped" for out in fn_outputs)


async def test_observe_syncs_task_status_platter_without_spam_clears_idle_and_survives_paused_hangup(
    continuity_voice_http,
):
    client, manager, _, service = continuity_voice_http
    session = service.state["sessions"][0]

    async def fake_dispatch(action, args, **kwargs):
        if action == "conversation.pause":
            session["status"] = "paused"
            session["executionSuspension"] = {
                "state": "paused",
                "epoch": "ep-hangup-1",
                "generationId": args["generationId"],
                "interruptionRevision": args["interruptionRevision"],
            }
            return {"accepted": True, "result": {"state": "paused", "completed": True}}
        return {"accepted": True, "result": {}}

    service.dispatch = fake_dispatch

    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "auto", "replyMode": "silent"})
    assert resp.status == 200
    call_id = (await resp.json())["id"]
    call = manager.call

    # Initial idle snapshot -> no task-status upsert at all.
    session["status"] = "idle"
    await call._sync_task_status_platter()
    assert service.ink_overlay.calls == []

    # Working snapshot -> single upsert; duplicate unchanged snapshot -> zero extra upserts.
    session.update(
        status="working",
        activity={"label": "Checking pinball prices"},
        interruptionRevision=1,
        collaborationGeneration={"id": "gen-obs-1", "interruptionRevision": 1},
    )
    await call._sync_task_status_platter()
    await call._sync_task_status_platter()
    await call._sync_task_status_platter()
    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert len(status_upserts) == 1
    assert "Working: Checking pinball prices" in status_upserts[0]["kind"]["text"]

    # Queued message transition -> updates platter cleanly.
    session["queuedMessages"] = {"status": "ready", "items": [{"id": "q1"}]}
    await call._sync_task_status_platter()
    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert len(status_upserts) == 2
    assert "1 queued" in status_upserts[-1]["kind"]["text"]

    # Completely idle -> removes voice-task-status-main once; repeated idle does not re-remove.
    session["status"] = "idle"
    session.pop("queuedMessages", None)
    await call._sync_task_status_platter()
    await call._sync_task_status_platter()
    status_removes = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.remove" and args["id"] == "voice-task-status-main"
    ]
    assert len(status_removes) == 1

    # Start working again, start real observe() loop, push snapshot, then hang up -> paused platter survives!
    service.ink_overlay.calls.clear()
    session.update(
        status="working",
        activity={"label": "Drafting checklist"},
        interruptionRevision=2,
        collaborationGeneration={"id": "gen-obs-2", "interruptionRevision": 2},
    )
    ready_resp = await client.post("/api/voice/ready", json={"id": call_id})
    assert ready_resp.status == 200
    await asyncio.sleep(0.05)

    # Initial observe() sync rendered Working platter.
    assert any(
        act == "ink.upsert" and args["id"] == "voice-task-status-main" and "Drafting checklist" in args["kind"]["text"]
        for act, args in service.ink_overlay.calls
    )

    # Live pushed snapshot through observe() updates platter to Paused even when compact_context is unchanged.
    session["status"] = "paused"
    session["executionSuspension"] = {"state": "paused", "epoch": "ep-obs-paused", "interruptionRevision": 2}
    service.push_snapshot()
    await asyncio.sleep(0.4)
    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert "Task paused" in status_upserts[-1]["kind"]["text"]

    # Transition back to working via pushed snapshot, then hang up -> paused platter survives!
    session["status"] = "working"
    session.pop("executionSuspension", None)
    service.push_snapshot()
    await asyncio.sleep(0.4)

    end_resp = await client.post("/api/voice/end", json={"id": call_id})
    assert end_resp.status == 200
    end_body = await end_resp.json()
    assert end_body["workPaused"] is True

    status_upserts = [
        args for act, args in service.ink_overlay.calls
        if act == "ink.upsert" and args["id"] == "voice-task-status-main"
    ]
    assert "Task paused" in status_upserts[-1]["kind"]["text"]
    assert not any(
        act == "ink.remove" and args["id"] == "voice-task-status-main"
        for act, args in service.ink_overlay.calls
    )


async def test_live_delegate_routes_pause_resume_cancel_keeping_call_live(continuity_voice_http):
    client, manager, socket, service = continuity_voice_http
    session = service.state["sessions"][0]
    dispatched: list[tuple[str, dict]] = []

    async def fake_dispatch(action, args, **kwargs):
        dispatched.append((action, dict(args)))
        if action == "conversation.pause":
            session["status"] = "paused"
            session["executionSuspension"] = {
                "state": "paused",
                "epoch": "ep-live-1",
                "generationId": args["generationId"],
                "interruptionRevision": args["interruptionRevision"],
            }
            return {"accepted": True, "result": {"state": "paused", "completed": True}}
        if action == "conversation.resume":
            session["status"] = "working"
            session["executionSuspension"]["state"] = "working"
            return {"accepted": True, "result": {"state": "working", "completed": True}}
        if action == "conversation.stop":
            session["status"] = "stopped"
            session.pop("executionSuspension", None)
            return {"accepted": True, "result": {"state": "stopped"}}
        raise AssertionError(f"Unexpected dispatch: {action}")

    service.dispatch = fake_dispatch
    resp = await client.post("/api/voice/connect", json={"sdp": "v=0", "provider": "live"})
    assert resp.status == 200
    call = manager.call
    session.update(
        status="working",
        interruptionRevision=3,
        collaborationGeneration={"id": "gen-live-1", "interruptionRevision": 3},
    )

    for idx, phrase in enumerate(
        (
            "Actually, pause that. Calculate 12,000 times 0.9",
            "Go ahead and resume",
            "Cancel that, discard it",
        ),
        start=1,
    ):
        await call.record("user", phrase, f"live-item-{idx}")
        await call.delegate_live(f"live-del-{idx}")

    assert call.closed is False and socket.closed is False
    assert service.calls == []
    assert [a for a, _ in dispatched] == ["conversation.pause", "conversation.resume", "conversation.stop"]
    assert dispatched[1][1] == {"sessionId": "main", "epoch": "ep-live-1", "interruptionRevision": 3}
    commentary = [
        ev["content"] for ev in socket.sent
        if ev.get("type") == "session.commentary.append"
    ]
    assert any("10,800" in msg for msg in commentary)
    assert any("Resumed task." in msg for msg in commentary)
    assert any("Task stopped." in msg for msg in commentary)
