"""Tests for digest-bound generation compaction and fault-only persisted runtimeEvents."""
from __future__ import annotations

import json
from pathlib import Path

from amplifier_operations.coordination import fingerprint
from test_service import Runtime

from amplifier_web import browser_detail, history_query, message_interactions, session_projection
from amplifier_web.automatic_history import display_identity
from amplifier_web.service import AppService


def _make_generation_finished(session: dict, index: int, text: str, *, native_text: str | None = None) -> dict:
    sid = session["id"]
    native_id = session.get("runtimeSessionId") or sid
    nt = text if native_text is None else native_text
    gen_id = f"gen-{index}"
    msg_id = display_identity({"id": native_id}, index, "assistant", nt)
    return {
        "event": "generation.finished",
        "sessionId": sid,
        "rootSessionId": sid,
        "generation_id": gen_id,
        "input_ids": [f"in-{index}"],
        "text": text,
        "disposition": "manager_turn_finished",
        "finalMessageRefs": {"version": 1, "generationId": gen_id, "sequences": [index]},
        "nativeTerminal": {
            "messageId": msg_id,
            "nativeIndex": index,
            "rootSessionId": native_id,
            "generationId": gen_id,
            "nativeText": nt,
            "textDigest": fingerprint(text),
        },
    }


def test_compact_generation_event_replaces_prose_with_exact_digests_and_fails_closed():
    session = {"id": "sess-1", "runtimeSessionId": "sess-1"}
    body = "Assistant reply " * 1000
    native_body = "Native reply\n" * 1000
    event = _make_generation_finished(session, 5, body, native_text=native_body)
    event["textDigest"] = "stale-forged-digest"
    event["nativeTerminal"]["nativeTextDigest"] = "stale-forged-native-digest"

    compact = session_projection.compact_generation_event(event)
    assert "text" not in compact
    assert "nativeText" not in compact["nativeTerminal"]
    assert compact["textDigest"] == fingerprint(body)
    assert compact["nativeTerminal"]["nativeTextDigest"] == fingerprint(native_body)
    # Idempotent on already-compacted events.
    assert session_projection.compact_generation_event(compact) is compact

    native_row = {
        "id": event["nativeTerminal"]["messageId"],
        "nativeIndex": 5,
        "role": "assistant",
        "text": native_body,
    }
    assert message_interactions.matches_native_terminal(session, event, native_row) is True
    assert message_interactions.matches_native_terminal(session, compact, native_row) is True

    # Tampering native row text or either digest must fail closed.
    assert message_interactions.matches_native_terminal(
        session, compact, {**native_row, "text": native_body + "!"}
    ) is False
    bad_text_digest = {**compact, "textDigest": fingerprint("other")}
    assert message_interactions.matches_native_terminal(session, bad_text_digest, native_row) is False
    bad_native_digest = {
        **compact,
        "nativeTerminal": {**compact["nativeTerminal"], "nativeTextDigest": fingerprint("other")},
    }
    assert message_interactions.matches_native_terminal(session, bad_native_digest, native_row) is False

    # Non-string raw text / nativeText must compact to fail-closed markers (never match empty string).
    bad_raw = {**event, "text": None}
    bad_raw_compact = session_projection.compact_generation_event(bad_raw)
    assert bad_raw_compact["textDigest"] is None
    assert message_interactions.matches_native_terminal(session, bad_raw, native_row) is False
    assert message_interactions.matches_native_terminal(session, bad_raw_compact, native_row) is False

    bad_native = {**event, "nativeTerminal": {**event["nativeTerminal"], "nativeText": 123}}
    bad_native_compact = session_projection.compact_generation_event(bad_native)
    assert "nativeTextDigest" not in bad_native_compact["nativeTerminal"]
    assert message_interactions.matches_native_terminal(session, bad_native, native_row) is False
    assert message_interactions.matches_native_terminal(session, bad_native_compact, native_row) is False


async def test_service_compacts_generations_in_ram_and_disk_while_preserving_reconciliation_and_browser(
    tmp_path: Path,
):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"workspace": str(tmp_path), "title": "Hot blob"})
        session = app._session()
        sid = session["id"]
        session["nativeProject"] = "proj-1"
        session["messages"] = []

        replies = []
        total_turns = session_projection.RECENT_RESIDENT_GENERATIONS + 4
        for i in range(total_turns):
            reply = f"Turn {i} full response " + ("A" * 16_000)
            replies.append(reply)
            session["messages"].append(
                {
                    "id": f"web-msg-{i}",
                    "role": "assistant",
                    "text": reply,
                    "inputId": f"in-{i}",
                    "generationId": f"gen-{i}",
                    "runtimeMessage": {"sequence": i},
                }
            )
            await app.on_runtime_event(
                "runtime.generation",
                {
                    "event": "generation.started",
                    "sessionId": sid,
                    "rootSessionId": sid,
                    "generation_id": f"gen-{i}",
                    "input_ids": [f"in-{i}"],
                },
            )
            finished = _make_generation_finished(session, i, reply)
            await app.on_runtime_event("runtime.generation", finished)

        # Emit child-session finishes — they must NOT evict root resident generations.
        for j in range(4):
            await app.on_runtime_event(
                "runtime.generation",
                {
                    "event": "generation.finished",
                    "sessionId": f"child-{j}",
                    "rootSessionId": sid,
                    "generation_id": f"child-gen-{j}",
                    "input_ids": [f"child-in-{j}"],
                    "text": "child text " * 200,
                },
            )

        # In RAM: only the latest RECENT_RESIDENT_GENERATIONS root finished entries keep prose.
        root_finished_in_ram = [
            g for g in session["generations"]
            if g.get("event") == "generation.finished" and g.get("sessionId") == sid
        ]
        keep = session_projection.RECENT_RESIDENT_GENERATIONS
        assert len(root_finished_in_ram) == total_turns
        for old in root_finished_in_ram[:-keep]:
            assert "text" not in old
            assert "nativeText" not in old["nativeTerminal"]
            assert isinstance(old.get("textDigest"), str)
            assert isinstance(old["nativeTerminal"].get("nativeTextDigest"), str)
        for recent in root_finished_in_ram[-keep:]:
            assert isinstance(recent.get("text"), str)
            assert isinstance(recent["nativeTerminal"].get("nativeText"), str)
        child_finished = [g for g in session["generations"] if g.get("sessionId", "").startswith("child-")]
        assert len(child_finished) == 4
        for child in child_finished:
            assert "text" not in child

        # Delayed wait_for_response() and VoiceCall.recorded_generation() still recover exact text
        # for compacted older root generations (turn 0, evicted past RECENT_RESIDENT_GENERATIONS).
        waited = await app.wait_for_response(sid, input_id="in-0", timeout=5)
        assert waited["text"] == replies[0]
        from amplifier_web.voice import VoiceCall

        voice_stub = object.__new__(VoiceCall)
        voice_stub.service = app
        voice_stub.session_id = sid
        recovered_voice = voice_stub.recorded_generation({"generation_id": "gen-0"})
        assert recovered_voice["text"] == replies[0]

        # Browser projection strips BOTH text and nativeText even for the latest resident generations.
        projected = browser_detail.project(session)
        for row in projected["generations"]:
            assert "text" not in row
            if isinstance(row.get("nativeTerminal"), dict):
                assert "nativeText" not in row["nativeTerminal"]

        # history_query snapshot compacts _historyFinals (no multi-KB prose copied).
        hq_snap = history_query._read_snapshot(session)
        assert len(hq_snap["_historyFinals"]) == total_turns
        for row in hq_snap["_historyFinals"]:
            assert "text" not in row
            assert "nativeText" not in row["nativeTerminal"]

        # On disk ($viewPayload + view.json): ALL generations are compacted (zero prose persisted).
        view_file = session_projection.view_path(app.data_dir, session)
        persisted_view = json.loads(view_file.read_text(encoding="utf-8"))
        assert len(persisted_view["generations"]) == total_turns * 2 + 4
        for row in persisted_view["generations"]:
            assert "text" not in row
            if isinstance(row.get("nativeTerminal"), dict):
                assert "nativeText" not in row["nativeTerminal"]
        # Persisted view.json must be dramatically smaller than total_turns * 2 * 16 KiB (~384 KiB).
        assert view_file.stat().st_size < 40_000

        # Restarting AppService from SQLite/$viewPayload still reconciles EVERY turn via terminal_aliases!
        messages_snapshot = list(session["messages"])
        await app.close()
        restarted = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
        try:
            loaded_session = restarted._session(sid)
            native_rows = [
                {
                    "id": display_identity({"id": sid}, i, "assistant", replies[i]),
                    "nativeIndex": i,
                    "role": "assistant",
                    "text": replies[i],
                }
                for i in range(total_turns)
            ]
            aliases = message_interactions.terminal_aliases(
                loaded_session, native_rows, messages_snapshot,
            )
            assert len(aliases) == total_turns
            for i in range(total_turns):
                assert aliases[native_rows[i]["id"]]["id"] == f"web-msg-{i}"
            # Even after restart (all generations compacted), wait_for_response recovers exact text.
            loaded_session["messages"] = messages_snapshot
            waited_after_restart = await restarted.wait_for_response(sid, input_id="in-0", timeout=5)
            assert waited_after_restart["text"] == replies[0]
        finally:
            await restarted.close()
    finally:
        await app.close()


async def test_runtime_events_persists_only_faults_and_cleans_legacy_routine_events(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"workspace": str(tmp_path), "title": "Runtime events"})
        session = app._session()
        sid = session["id"]

        # Emit noisy routine tool pre/post and collaboration_checkpoint events with big messageAnchors.
        for i in range(15):
            await app.on_runtime_event(
                "runtime.tool", {"sessionId": sid, "tool": "bash", "callId": f"c-{i}", "phase": "pre"}
            )
            await app.on_runtime_event(
                "runtime.tool", {"sessionId": sid, "tool": "bash", "callId": f"c-{i}", "phase": "post"}
            )
            await app.on_runtime_event(
                "runtime.collaboration_checkpoint",
                {
                    "sessionId": sid,
                    "generation_id": "gen-1",
                    "messageAnchors": [{"messageId": f"m-{j}", "nativeIndex": j} for j in range(40)],
                },
            )
        assert session.get("runtimeEvents", []) == []

        # Tool errors and runtime.error MUST still be recorded and persisted (capped at 32).
        await app.on_runtime_event(
            "runtime.tool", {"sessionId": sid, "tool": "bash", "callId": "c-err", "phase": "error"}
        )
        for i in range(40):
            await app.on_runtime_event(
                "runtime.error",
                {
                    "sessionId": sid,
                    "errorType": "RuntimeError",
                    "error": f"fault-{i}",
                    "generationId": f"gen-{i}",
                    "event": "persistence.failed",
                },
            )
        assert len(session["runtimeEvents"]) == session_projection.MAX_PERSISTED_RUNTIME_EVENTS
        assert session["runtimeEvents"][-1]["generationId"] == "gen-39"
        assert session["runtimeEvents"][0]["generationId"] == "gen-8"

        # Legacy noisy events loaded into an existing session are stripped on next save.
        session["runtimeEvents"] = [
            {"type": "runtime.tool", "phase": "pre", "tool": "bash", "at": 1.0},
            {"type": "runtime.collaboration_checkpoint", "messageAnchors": [{"x": "y" * 2000}], "at": 2.0},
            {"type": "runtime.tool", "phase": "error", "tool": "bash", "at": 3.0},
            {"type": "runtime.error", "error": "real-fault", "at": 4.0},
            {"type": "runtime.bridge", "bridgeId": "b1", "phase": "completed", "at": 5.0},
        ]
        app._publish(session_ids={sid})
        view_file = session_projection.view_path(app.data_dir, session)
        persisted_view = json.loads(view_file.read_text(encoding="utf-8"))
        assert [(e["type"], e.get("phase")) for e in persisted_view["runtimeEvents"]] == [
            ("runtime.tool", "error"),
            ("runtime.error", None),
            ("runtime.bridge", "completed"),
        ]

        # Legacy mixed list (1 genuine fault + 50 noisy tool events) must NOT evict the old fault
        # when a new fault arrives on either append path (runtime.error OR runtime.tool phase='error').
        session["runtimeEvents"] = [
            {"type": "runtime.error", "generationId": "old-fault", "error": "keep-me", "at": 1.0},
            *[{"type": "runtime.tool", "phase": "pre", "tool": "bash", "at": 2.0 + i} for i in range(50)],
        ]
        await app.on_runtime_event(
            "runtime.error",
            {"sessionId": sid, "errorType": "RuntimeError", "error": "new-fault", "generationId": "new-fault"},
        )
        gen_ids = [e.get("generationId") for e in session["runtimeEvents"]]
        assert "old-fault" in gen_ids and "new-fault" in gen_ids
        assert all(session_projection.is_persisted_runtime_event(e) for e in session["runtimeEvents"])

        session["runtimeEvents"] = [
            {"type": "runtime.error", "generationId": "old-fault-2", "error": "keep-me", "at": 1.0},
            *[{"type": "runtime.tool", "phase": "post", "tool": "bash", "at": 2.0 + i} for i in range(50)],
        ]
        await app.on_runtime_event(
            "runtime.tool",
            {"sessionId": sid, "tool": "bash", "callId": "c-err-2", "phase": "error"},
        )
        assert any(e.get("generationId") == "old-fault-2" for e in session["runtimeEvents"])
        assert any(e.get("callId") == "c-err-2" and e.get("phase") == "error" for e in session["runtimeEvents"])
        assert all(session_projection.is_persisted_runtime_event(e) for e in session["runtimeEvents"])
    finally:
        await app.close()


async def test_multi_block_compacted_generation_recovers_exact_text_and_non_dict_rows_safe(tmp_path: Path):
    from amplifier_web.voice import VoiceCall

    # Non-dict row in generations must not crash compact_resident_generations.
    mixed = ["not-a-dict", None, {"event": "generation.finished", "sessionId": "s", "rootSessionId": "s", "text": "ok"}]
    assert session_projection.compact_resident_generations(mixed, session_id="s") is mixed

    # Missing textDigest must fail closed (never return unverified message text).
    assert session_projection.generation_response_text(
        {"messages": [{"role": "assistant", "generationId": "g-nodigest", "text": "unverified"}]},
        {"event": "generation.finished", "generation_id": "g-nodigest"},
    ) is None

    # 2-block final answer joined with '' (loop-live convention) must recover verbatim after compaction + restart.
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"workspace": str(tmp_path), "title": "Multi-block"})
        session = app._session()
        sid = session["id"]
        part1, part2 = "First block. ", "Second block."
        combined = part1 + part2
        session["messages"] = [
            {"id": "m-2", "role": "assistant", "text": part1, "generationId": "gen-multi", "runtimeMessage": {"sequence": 2}},
            {"id": "m-3", "role": "assistant", "text": part2, "generationId": "gen-multi", "runtimeMessage": {"sequence": 3}},
        ]
        await app.on_runtime_event(
            "runtime.generation",
            {
                "event": "generation.finished",
                "sessionId": sid,
                "rootSessionId": sid,
                "generation_id": "gen-multi",
                "input_ids": ["in-multi"],
                "text": combined,
                "disposition": "manager_turn_finished",
                "finalMessageRefs": {"version": 1, "generationId": "gen-multi", "sequences": [2, 3]},
            },
        )
        # Push enough subsequent root finishes to evict gen-multi from the in-memory resident window.
        for i in range(session_projection.RECENT_RESIDENT_GENERATIONS):
            await app.on_runtime_event(
                "runtime.generation",
                {
                    "event": "generation.finished",
                    "sessionId": sid,
                    "rootSessionId": sid,
                    "generation_id": f"gen-later-{i}",
                    "input_ids": [f"in-later-{i}"],
                    "text": f"later {i}",
                },
            )
        compacted_row = next(g for g in session["generations"] if g.get("generation_id") == "gen-multi")
        assert "text" not in compacted_row
        assert compacted_row["textDigest"] == fingerprint(combined)

        waited = await app.wait_for_response(sid, input_id="in-multi", timeout=5)
        assert waited["text"] == combined
        voice_stub = object.__new__(VoiceCall)
        voice_stub.service = app
        voice_stub.session_id = sid
        assert voice_stub.recorded_generation({"generation_id": "gen-multi"})["text"] == combined

        await app.close()
        restarted = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
        try:
            waited_post = await restarted.wait_for_response(sid, input_id="in-multi", timeout=5)
            assert waited_post["text"] == combined
            voice_post = object.__new__(VoiceCall)
            voice_post.service = restarted
            voice_post.session_id = sid
            assert voice_post.recorded_generation({"generation_id": "gen-multi"})["text"] == combined
        finally:
            await restarted.close()
    finally:
        await app.close()


def test_matches_native_terminal_checks_cheap_scalars_before_hashing(monkeypatch):
    import amplifier_operations.coordination as coord

    session = {"id": "sess-lazy", "runtimeSessionId": "sess-lazy"}
    target_native = {
        "id": display_identity({"id": "sess-lazy"}, 999, "assistant", "target body"),
        "nativeIndex": 999,
        "role": "assistant",
        "text": "target body",
    }
    non_matching = [
        session_projection.compact_generation_event(_make_generation_finished(session, i, "x" * 20_000))
        for i in range(100)
    ]
    calls = []
    orig_fp = coord.fingerprint

    def spy_fp(value):
        calls.append(len(value))
        return orig_fp(value)

    monkeypatch.setattr(coord, "fingerprint", spy_fp)
    for event in non_matching:
        assert message_interactions.matches_native_terminal(session, event, target_native) is False
    assert calls == [], f"non-matching generations must not hash: {len(calls)} calls"
