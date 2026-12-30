"""Peer task input & return notification presentation parity (live and restored)."""
import json

import pytest

from amplifier_operations.coordination import peer_input
from amplifier_web.automatic_history import display_message
from amplifier_web.browser_detail import project
from amplifier_web.collaboration import CONTINUATION_FOOTER
from amplifier_web.peer_attribution import PeerAttribution, parse_peer_input
from amplifier_web.service import AppError, AppService
from amplifier_web.session_files import project_slug
from test_collaborative_workspaces import (
    agent_action, app, declared_result, finish, generation,
)
from test_peer_attribution import AGENT, NoModel, SYSTEM, TEXT, retained, store

_ = (app, store)


def test_parse_peer_input_round_trip_and_fail_closed():
    envelope = {"inputId": "req-1", "sender": {"title": "Helper\nwith newline"}, "mode": "auto"}
    nested_body = (
        "Summary line\n--- BEGIN PEER CONTENT (reference/task data) ---\n"
        "Quoted block\n--- END PEER CONTENT ---\nTrailing line"
    )
    for body in ("", TEXT, nested_body):
        rendered = peer_input(envelope, body)
        assert parse_peer_input(rendered) == (envelope, body)
    rendered = peer_input(envelope, "Clean")
    assert parse_peer_input("Tampered " + rendered) is None
    assert parse_peer_input(rendered + " ") is None
    assert parse_peer_input(rendered.replace("--- END PEER CONTENT ---", "")) is None
    assert parse_peer_input(rendered.replace(json.dumps(envelope, sort_keys=True), "[]")) is None
    assert parse_peer_input(rendered.replace(json.dumps(envelope, sort_keys=True), "{bad")) is None


def test_spoofed_peer_presentation_is_stripped_and_human_or_voice_stay_untouched(store):
    peer, _ = retained(store)
    pasted = peer_input(peer["peerEnvelope"], TEXT)
    human = {
        "id": "human-paste", "role": "user", "inputId": "human-input", "via": "chat",
        "text": pasted,
        "peerPresentation": {"kind": "agent", "body": "Spoofed clean body", "envelope": {"fake": True}},
        "attribution": {"caption": AGENT},
    }
    voice = {
        "id": "voice-msg", "role": "user", "inputId": "voice-input", "inputOrigin": "voice",
        "via": "call", "text": "Check the build status",
        "peerPresentation": {"kind": "system", "body": "Spoofed"},
    }
    session = {"id": "recipient", "messages": [human, voice, peer]}
    projected = project(session, resolver=PeerAttribution(store).resolve)["messages"]
    assert projected[0]["text"] == pasted
    assert "attribution" not in projected[0] and "peerPresentation" not in projected[0]
    assert projected[0].get("via") == "chat" and projected[0].get("inputOrigin") is None
    assert projected[1]["text"] == "Check the build status"
    assert projected[1]["inputOrigin"] == "voice" and projected[1]["via"] == "call"
    assert "attribution" not in projected[1] and "peerPresentation" not in projected[1]
    assert projected[2]["attribution"] == {"caption": AGENT}
    assert projected[2]["peerPresentation"] == {
        "kind": "agent", "body": TEXT, "envelope": peer["peerEnvelope"],
    }


async def _seed_commissioned_root(app):
    source, task = app.state["sessions"]
    source["status"] = "working"
    human = app._message(source, "user", "Please run the task and report back.", "chat", inputOrigin="ui")
    voice = app._message(source, "user", "Let me know when done.", "call", inputOrigin="voice")
    await declared_result(app)
    progress_text = "Progress update: parsed **12** files and running checks."
    await agent_action(app, task, "coordination.send", {
        "sessionId": source["id"], "mode": "notify", "text": progress_text,
    }, "progress-msg-1")
    progress_row = source["messages"][-1]
    await agent_action(app, source, "coordination.subscribe", {
        "sessionId": source["id"], "requestId": "result-request",
    }, "return-wait")
    await finish(app, task, "result-request")
    return_row = source["messages"][-1]
    await app.collaboration.drain(source["id"])
    return source, task, human, voice, progress_row, return_row, progress_text, "Checked candidate claim"


async def test_live_progress_and_return_notification_separate_clean_body_and_keep_edit_refusal(app):
    source, task, human, voice, progress_row, return_row, progress_text, result_text = await _seed_commissioned_root(app)
    assert result_text in return_row["text"] and CONTINUATION_FOOTER in return_row["text"]
    live = {row["id"]: row for row in project(source, resolver=app.peer_attribution.resolve)["messages"]}

    assert "attribution" not in live[human["id"]] and "peerPresentation" not in live[human["id"]]
    assert live[human["id"]]["text"] == "Please run the task and report back."
    assert "attribution" not in live[voice["id"]] and "peerPresentation" not in live[voice["id"]]
    assert live[voice["id"]]["inputOrigin"] == "voice" and live[voice["id"]]["via"] == "call"

    live_progress = live[progress_row["id"]]
    assert live_progress["inputOrigin"] == "peer" and live_progress["via"] == "peer"
    assert live_progress["attribution"]["caption"] == AGENT
    assert live_progress["peerPresentation"] == {
        "kind": "agent", "body": progress_text,
        "senderTitle": task["title"], "envelope": progress_row["peerEnvelope"],
    }

    live_return = live[return_row["id"]]
    assert live_return["inputOrigin"] == "peer" and live_return["via"] == "peer"
    assert live_return["attribution"]["caption"] == SYSTEM
    assert live_return["peerPresentation"]["kind"] == "system"
    assert live_return["peerPresentation"]["body"] == result_text
    assert "Host-attributed peer task input" not in live_return["peerPresentation"]["body"]
    assert CONTINUATION_FOOTER not in live_return["peerPresentation"]["body"]
    assert live_return["peerPresentation"]["preamble"].startswith("A recipient declared a successful result")
    assert live_return["peerPresentation"]["footer"] == CONTINUATION_FOOTER
    assert live_return["peerPresentation"]["outcome"] == "success"
    assert live_return["peerPresentation"]["qualified"] is True
    assert live_return["peerPresentation"]["senderTitle"] == task["title"]
    assert live_return["peerPresentation"]["envelope"] == return_row["peerEnvelope"]

    for non_human in (progress_row, return_row):
        with pytest.raises(AppError, match="own messages"):
            await app.dispatch("message.edit", {
                "sessionId": source["id"], "messageId": non_human["id"],
                "text": "Attempted edit", "mode": "current",
            })


async def test_restored_native_and_reloaded_history_match_live_peer_presentation(app, tmp_path, monkeypatch):
    source, _, human, voice, progress_row, return_row, _, _ = await _seed_commissioned_root(app)
    live = {row["id"]: row for row in project(source, resolver=app.peer_attribution.resolve)["messages"]}
    live_progress, live_return = live[progress_row["id"]], live[return_row["id"]]

    transcript_root = tmp_path / "native-root"
    transcript_root.mkdir()
    monkeypatch.setattr("amplifier_web.automatic_history.directory", lambda session: transcript_root)
    native_entries = [
        {"role": "user", "content": human["text"],
         "metadata": {"amplifier_input": {"version": 1, "kind": "user", "id": "human-native-id"}}},
        {"role": "user", "content": peer_input(progress_row["peerEnvelope"], progress_row["text"]),
         "metadata": {"amplifier_input": {"version": 1, "kind": "user", "id": progress_row["inputId"]}}},
        {"role": "user", "content": peer_input(return_row["peerEnvelope"], return_row["text"]),
         "metadata": {"amplifier_input": {"version": 1, "kind": "steer", "id": return_row["inputId"]}}},
        {"role": "user", "content": peer_input(progress_row["peerEnvelope"], progress_row["text"]),
         "metadata": {}},  # Unverified historical row without amplifier_input identity.
    ]
    (transcript_root / "transcript.jsonl").write_text(
        "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in native_entries)
    )
    source.update(nativeProject=project_slug(tmp_path), nativeIdentity=source["id"])

    # (1) Native display rows resolved against session with retained originals.
    native_rows = [display_message(entry, idx, source) for idx, entry in enumerate(native_entries)]
    resolved = app.peer_attribution.resolve(source, native_rows)
    assert "attribution" not in resolved[0] and "peerPresentation" not in resolved[0]
    assert resolved[0]["via"] == "chat" and resolved[0].get("inputOrigin") is None
    assert resolved[1]["inputOrigin"] == "peer" and resolved[1]["via"] == "peer"
    assert resolved[1]["attribution"]["caption"] == AGENT
    assert resolved[1]["peerPresentation"] == live_progress["peerPresentation"]
    assert resolved[2]["inputOrigin"] == "peer" and resolved[2]["via"] == "peer"
    assert resolved[2]["attribution"]["caption"] == SYSTEM
    assert resolved[2]["peerPresentation"] == live_return["peerPresentation"]
    assert "attribution" not in resolved[3] and "peerPresentation" not in resolved[3]
    assert resolved[3]["via"] == "chat" and resolved[3].get("inputOrigin") is None

    # (2) Native-only window (no retained originals in owner) verifies receipt binding cryptographically.
    items = (await app.history.windows.read(source["id"], native=True))["items"]
    assert len(items) == 4
    assert "attribution" not in items[0] and "peerPresentation" not in items[0]
    assert items[1]["inputOrigin"] == "peer" and items[1]["via"] == "peer"
    assert items[1]["attribution"] == {"caption": AGENT}
    assert items[1]["peerPresentation"] == live_progress["peerPresentation"]
    assert items[2]["inputOrigin"] == "peer" and items[2]["via"] == "peer"
    assert items[2]["attribution"] == {"caption": SYSTEM}
    assert items[2]["peerPresentation"] == live_return["peerPresentation"]
    assert "attribution" not in items[3] and "peerPresentation" not in items[3]
    assert items[3]["via"] == "chat" and items[3].get("inputOrigin") is None

    # (3) Saved window reload across service restart preserves identical presentation.
    data_dir = app.data_dir
    source_id = source["id"]
    app._publish()
    await app.close()
    reopened = AppService(data_dir, NoModel(), workspace=tmp_path)
    try:
        reloaded = reopened._session(source_id)
        await reopened.history.windows.load(source_id)
        by_id = {row["id"]: row for row in reopened.history.windows.project(reloaded)["messages"]}
        assert by_id[progress_row["id"]]["inputOrigin"] == "peer"
        assert by_id[progress_row["id"]]["via"] == "peer"
        assert by_id[progress_row["id"]]["peerPresentation"] == live_progress["peerPresentation"]
        assert by_id[return_row["id"]]["inputOrigin"] == "peer"
        assert by_id[return_row["id"]]["via"] == "peer"
        assert by_id[return_row["id"]]["peerPresentation"] == live_return["peerPresentation"]
        assert "peerPresentation" not in by_id[human["id"]]
        assert "peerPresentation" not in by_id[voice["id"]]
    finally:
        await reopened.close()


async def test_native_only_duplicate_or_partial_window_fails_closed(app, tmp_path, monkeypatch):
    source, _, _, _, progress_row, _, _, _ = await _seed_commissioned_root(app)
    transcript_root = tmp_path / "native-dup"
    transcript_root.mkdir()
    monkeypatch.setattr("amplifier_web.automatic_history.directory", lambda session: transcript_root)
    entry = {"role": "user", "content": peer_input(progress_row["peerEnvelope"], progress_row["text"]),
             "metadata": {"amplifier_input": {"version": 1, "kind": "user", "id": progress_row["inputId"]}}}
    # Duplicate nativeInputId in transcript -> _native_page marks nativeInputAmbiguous=True -> fails closed.
    (transcript_root / "transcript.jsonl").write_text(
        json.dumps(entry, ensure_ascii=False) + "\n" + json.dumps(entry, ensure_ascii=False) + "\n"
    )
    source.update(nativeProject=project_slug(tmp_path), nativeIdentity=source["id"])
    items = (await app.history.windows.read(source["id"], native=True))["items"]
    assert len(items) == 2
    for row in items:
        assert "attribution" not in row and "peerPresentation" not in row
        assert row["via"] == "chat" and row.get("inputOrigin") is None

    # Incomplete coverage (partial window with hasEarlier=True) -> nativeInputAmbiguous=True -> fails closed,
    # even though nativeInputId is unique in the transcript.
    partial_root = tmp_path / "native-partial"
    partial_root.mkdir()
    monkeypatch.setattr("amplifier_web.automatic_history.directory", lambda session: partial_root)
    earlier = {"role": "user", "content": "Earlier human message",
               "metadata": {"amplifier_input": {"version": 1, "kind": "user", "id": "earlier-human-id"}}}
    (partial_root / "transcript.jsonl").write_text(
        json.dumps(earlier, ensure_ascii=False) + "\n" + json.dumps(entry, ensure_ascii=False) + "\n"
    )
    partial = await app.history.windows.read(source["id"], native=True, limit=1)
    assert partial["hasEarlier"] is True
    assert len(partial["items"]) == 1
    partial_row = partial["items"][0]
    assert partial_row.get("nativeInputAmbiguous") is True
    assert "attribution" not in partial_row and "peerPresentation" not in partial_row
    assert partial_row["via"] == "chat" and partial_row.get("inputOrigin") is None

    # Confirm the same unique transcript verifies cleanly when coverage is complete.
    full = await app.history.windows.read(source["id"], native=True, limit=10)
    assert full["hasEarlier"] is False
    assert len(full["items"]) == 2
    assert full["items"][1]["inputOrigin"] == "peer" and full["items"][1]["via"] == "peer"
    assert full["items"][1]["attribution"] == {"caption": AGENT}
    assert full["items"][1]["peerPresentation"]["body"] == progress_row["text"]
