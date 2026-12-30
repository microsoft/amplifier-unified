"""Tests for digest-bound generation compaction and fault-only persisted runtimeEvents."""
from __future__ import annotations

import json
from pathlib import Path

from amplifier_operations.coordination import fingerprint
from amplifier_web import browser_detail, history_query, message_interactions, session_projection
from amplifier_web.automatic_history import display_identity
from amplifier_web.service import AppService
from test_service import Runtime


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
        for i in range(8):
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

        # In RAM: only the latest RECENT_RESIDENT_GENERATIONS (2) finished entries keep prose.
        finished_in_ram = [g for g in session["generations"] if g.get("event") == "generation.finished"]
        assert len(finished_in_ram) == 8
        for old in finished_in_ram[:-2]:
            assert "text" not in old
            assert "nativeText" not in old["nativeTerminal"]
            assert isinstance(old.get("textDigest"), str)
            assert isinstance(old["nativeTerminal"].get("nativeTextDigest"), str)
        for recent in finished_in_ram[-2:]:
            assert isinstance(recent.get("text"), str)
            assert isinstance(recent["nativeTerminal"].get("nativeText"), str)

        # Browser projection strips BOTH text and nativeText even for the latest 2 generations.
        projected = browser_detail.project(session)
        for row in projected["generations"]:
            assert "text" not in row
            if isinstance(row.get("nativeTerminal"), dict):
                assert "nativeText" not in row["nativeTerminal"]

        # history_query snapshot compacts _historyFinals (no multi-KB prose copied).
        hq_snap = history_query._read_snapshot(session)
        assert len(hq_snap["_historyFinals"]) == 8
        for row in hq_snap["_historyFinals"]:
            assert "text" not in row
            assert "nativeText" not in row["nativeTerminal"]

        # On disk ($viewPayload + view.json): ALL 8 generations are compacted (zero prose persisted).
        view_file = session_projection.view_path(app.data_dir, session)
        persisted_view = json.loads(view_file.read_text(encoding="utf-8"))
        assert len(persisted_view["generations"]) == 16
        for row in persisted_view["generations"]:
            assert "text" not in row
            if isinstance(row.get("nativeTerminal"), dict):
                assert "nativeText" not in row["nativeTerminal"]
        # Persisted view.json must be dramatically smaller than 8 * 2 * 16 KiB (~256 KiB).
        assert view_file.stat().st_size < 32_000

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
                for i in range(8)
            ]
            aliases = message_interactions.terminal_aliases(
                loaded_session, native_rows, messages_snapshot,
            )
            assert len(aliases) == 8
            for i in range(8):
                assert aliases[native_rows[i]["id"]]["id"] == f"web-msg-{i}"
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
    finally:
        await app.close()
