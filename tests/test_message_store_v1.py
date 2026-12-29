"""Regression coverage for keyed SQLite session message storage (messageProjection == 1)."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from amplifier_web import managed_deletion, message_store, resource_files, state_records
from amplifier_web.cold_display import MARKER, ColdRecord, cold_snapshot, detached, load, materialize
from amplifier_web.service import AppService
from amplifier_web.storage_layout import STORAGE_LAYOUT_SUPPORTED_VERSION
from test_service import Runtime


def _make_message(idx: int, *, role: str = "assistant", payload_chars: int = 256) -> dict:
    return {
        "id": f"m-{idx}",
        "role": role,
        "text": f"message-{idx}-" + ("x" * payload_chars),
        "createdAt": 1000 + idx,
    }


def test_message_store_diff_sync_unchanged_update_truncate_and_incarnation(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-messages"
        messages = [_make_message(i, role="user" if i % 2 == 0 else "assistant") for i in range(120)]
        ref1 = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()
        assert ref1 == {
            "$sqliteMessages": sid,
            "incarnation": 1,
            "messageProjection": 1,
            "count": 120,
        }
        assert message_store.load_messages(app.db, ref1, owner=sid) == messages
        assert app.db.execute("SELECT MAX(version) FROM storage_layout").fetchone()[0] == STORAGE_LAYOUT_SUPPORTED_VERSION

        # Syncing identical messages performs 0 SQLite changes and keeps generation == 1.
        gen1 = message_store.current_generation(app.db, ref1, owner=sid)
        changes_before = app.db.total_changes
        ref_same = message_store.sync_messages(app.db, sid, messages, existing_ref=ref1)
        app.db.commit()
        assert ref_same == ref1
        assert app.db.total_changes == changes_before
        assert message_store.current_generation(app.db, ref_same, owner=sid) == gen1

        # Updating 1 streaming tail message writes ONLY 1 row + 1 metadata row.
        changes_before = app.db.total_changes
        messages[-1]["text"] += " streamed-token"
        ref2 = message_store.sync_messages(app.db, sid, messages, existing_ref=ref1)
        app.db.commit()
        assert app.db.total_changes - changes_before == 2
        assert ref2["incarnation"] == 1 and ref2["count"] == 120
        assert message_store.current_generation(app.db, ref2, owner=sid) == gen1 + 1
        assert message_store.load_messages(app.db, ref2, owner=sid)[-1]["text"].endswith("streamed-token")

        # Truncating messages deletes tail rows cleanly.
        short = messages[:10]
        ref3 = message_store.sync_messages(app.db, sid, short, existing_ref=ref2)
        app.db.commit()
        assert ref3["count"] == 10
        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid,)).fetchone()[0] == 10
        assert message_store.load_messages(app.db, ref3, owner=sid) == short

        # Cross-owner read & missing row must fail loud.
        with pytest.raises(ValueError, match="different owner"):
            message_store.load_messages(app.db, ref3, owner="other-session")
        app.db.execute("DELETE FROM session_message_rows WHERE session_id=? AND seq=3", (sid,))
        with pytest.raises(ValueError, match="incomplete or out of sequence"):
            message_store.load_messages(app.db, ref3, owner=sid)
        app.db.rollback()

        # Deleting and re-syncing advances incarnation monotonically so old ref3 fails loud.
        message_store.delete_session(app.db, sid)
        app.db.commit()
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            message_store.load_messages(app.db, ref3, owner=sid)
        ref4 = message_store.sync_messages(app.db, sid, short)
        app.db.commit()
        assert ref4["incarnation"] == 2
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            message_store.load_messages(app.db, ref3, owner=sid)
    finally:
        app.db.close()


def test_message_store_rejects_embedded_resources_and_enforces_snapshot_fences(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-mfence"
        bad = [{"id": "m-bad", "blob": {"$resource": "a" * 64, "bytes": 10}}]
        with pytest.raises(ValueError, match=r"embedded \$resource"):
            message_store.sync_messages(app.db, sid, bad)

        messages = [_make_message(i) for i in range(15)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()

        row = ColdRecord({"id": sid, MARKER: {"messages": ref}}, app.db)
        snap = cold_snapshot(row)
        det = detached(row)
        det_nested = detached(det)

        messages[0]["text"] = "mutated-after-snapshot"
        message_store.sync_messages(app.db, sid, messages, existing_ref=ref)
        app.db.commit()

        # cold_snapshot froze its copy at the snapshot boundary.
        assert snap["messages"][0]["text"].startswith("message-0-")
        # detached() and nested detached() fail loud because generation advanced.
        with pytest.raises(ValueError, match="changed during selection"):
            _ = det["messages"]
        with pytest.raises(ValueError, match="changed during selection"):
            _ = det_nested["messages"]
        with pytest.raises(ValueError, match="changed during selection"):
            materialize(det, app.db)
        # Live row reads the updated committed rows cleanly.
        assert row["messages"][0]["text"] == "mutated-after-snapshot"
    finally:
        app.db.close()


def test_streaming_message_saves_write_zero_artifact_files(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        row = app._new_session({"workspace": str(tmp_path)})
        row["messages"] = [_make_message(i, payload_chars=512) for i in range(120)]
        app._state["sessions"].append(row)
        app._publish(session_ids={row["id"]}, record_only=True)

        artifacts_dir = resource_files.root(app.db)
        artifacts_before = set(artifacts_dir.iterdir()) if artifacts_dir.exists() else set()

        # Simulate 5 streaming updates to the tail message.
        for step in range(5):
            row["messages"][-1]["text"] += f" chunk-{step}"
            app._publish(session_ids={row["id"]}, detail_only=True, record_only=True)

        artifacts_after = set(artifacts_dir.iterdir()) if artifacts_dir.exists() else set()
        assert artifacts_after == artifacts_before, "Streaming message updates must not create artifacts/*.json blobs"

        # Verify committed view payload references SQLite messages and loads exact latest text.
        descriptor = next(s for s in state_records.load(app.db)["sessions"] if s["id"] == row["id"])
        saved_view = load(app.db, descriptor["$viewPayload"])
        msg_ref = saved_view[MARKER]["messages"]
        assert message_store.is_sqlite_reference(msg_ref)
        loaded = load(app.db, msg_ref)
        assert loaded == row["messages"]
        assert loaded[-1]["text"].endswith("chunk-4")
    finally:
        app.db.close()


def test_embedded_resource_in_messages_falls_back_to_legacy_resource_store(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        row = app._new_session({"workspace": str(tmp_path)})
        row["messages"] = [_make_message(i, payload_chars=300) for i in range(80)]
        row["messages"][0]["nested"] = {"$resource": "b" * 64, "bytes": 4}
        app._state["sessions"].append(row)
        app._publish(session_ids={row["id"]}, record_only=True)

        descriptor = next(s for s in state_records.load(app.db)["sessions"] if s["id"] == row["id"])
        saved_view = load(app.db, descriptor["$viewPayload"])
        msg_ref = saved_view[MARKER]["messages"]
        assert "$resource" in msg_ref
        assert not message_store.is_sqlite_reference(msg_ref)
        assert load(app.db, msg_ref) == row["messages"]
    finally:
        app.db.close()


async def test_cold_retirement_reverse_window_paging_and_restart(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        row = app._new_session({"workspace": str(tmp_path)})
        sid = row["id"]
        row["messages"] = [_make_message(i, payload_chars=256) for i in range(150)]
        expected = copy.deepcopy(row["messages"])
        app._state["sessions"].append(row)
        app._publish(session_ids={sid})

        app._state["selectedSessionId"] = None
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)
        retired = app.cold_display.retire(force=True)
        assert sid in retired
        assert not dict.__contains__(row, "messages")
        msg_ref = dict.get(row, MARKER)["messages"]
        assert message_store.is_sqlite_reference(msg_ref)

        # O(limit) detached reverse window paging over SQLite without hydrating row['messages'].
        page1 = await app.history.windows.read(sid, limit=60)
        assert not dict.__contains__(row, "messages")
        assert len(page1["items"]) == 60
        assert page1["items"][0]["id"] == "m-90"
        assert page1["items"][-1]["id"] == "m-149"
        assert page1["hasEarlier"] is True
        assert page1["before"] is not None

        page2 = await app.history.windows.read(sid, before=page1["before"], limit=60)
        assert len(page2["items"]) == 60
        assert page2["items"][0]["id"] == "m-30"
        assert page2["items"][-1]["id"] == "m-89"
        assert page2["hasEarlier"] is True

        page3 = await app.history.windows.read(sid, before=page2["before"], limit=60)
        assert len(page3["items"]) == 30
        assert page3["items"][0]["id"] == "m-0"
        assert page3["items"][-1]["id"] == "m-29"
        assert page3["hasEarlier"] is False
        assert page3["before"] is None

        # Mutating SQLite generation invalidates prior page cursor cleanly.
        updated = copy.deepcopy(expected)
        updated[-1]["text"] = "changed-on-disk"
        message_store.sync_messages(app.db, sid, updated, existing_ref=msg_ref)
        app.db.commit()
        with pytest.raises(ValueError, match="changed"):
            await app.history.windows.read(sid, before=page1["before"], limit=60)

        # Restart preserves cold SQLite messages intact.
        home, workspace = app.data_dir, app.default_workspace
        await app.close()
        reopened = AppService(home, workspace=workspace, runtime=Runtime())
        try:
            assert reopened._session(sid)["messages"] == updated
        finally:
            await reopened.close()
    finally:
        if not app.closed:
            await app.close()


async def test_managed_deletion_cleans_sqlite_messages_and_protects_shared_attachments(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"location": {"kind": "managed"}, "title": "To delete"})
        sid1 = app.state["selectedSessionId"]
        row1 = app._session(sid1)
        row1["messages"] = [
            {"id": f"a-{i}", "role": "user", "text": "shared-att-id-12345 " + ("x" * 1200)}
            for i in range(20)
        ]
        app._publish(session_ids={sid1})

        await app.dispatch("session.create", {"location": {"kind": "managed"}, "title": "Retained"})
        sid2 = app.state["selectedSessionId"]
        row2 = app._session(sid2)
        row2["messages"] = [
            {"id": f"b-{i}", "role": "user", "text": "shared-att-id-12345 " + ("y" * 1200)}
            for i in range(20)
        ]
        app._publish(session_ids={sid2})

        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid1,)).fetchone()[0] == 20
        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid2,)).fetchone()[0] == 20

        # _retained_sqlite_attachments protects attachments referenced in session 2's SQLite messages.
        found = managed_deletion._retained_sqlite_attachments(
            app.db, {sid1}, {"shared-att-id-12345", "unreferenced-att-999"},
        )
        assert found == {"shared-att-id-12345"}

        # Deleting session 1 removes its SQLite message rows & meta while preserving session 2.
        preview = (await app.dispatch("session.deletePreview", {"id": sid1}))["result"]
        await app.dispatch("session.delete", {"id": sid1, "confirmationToken": preview["confirmationToken"]})
        await managed_deletion.wait_pending_purges(app)

        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid1,)).fetchone()[0] == 0
        assert app.db.execute("SELECT COUNT(*) FROM session_message_meta WHERE session_id=?", (sid1,)).fetchone()[0] == 0
        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid2,)).fetchone()[0] == 20
        assert len(app._session(sid2)["messages"]) == 20
    finally:
        await app.close()


def test_env_flag_can_opt_out_to_legacy_json_message_store(monkeypatch):
    monkeypatch.setenv("AMPLIFIER_MESSAGE_STORE", "json")
    assert message_store.use_sqlite_messages() is False
    monkeypatch.setenv("AMPLIFIER_MESSAGE_STORE", "sqlite")
    assert message_store.use_sqlite_messages() is True
    monkeypatch.delenv("AMPLIFIER_MESSAGE_STORE", raising=False)
    assert message_store.use_sqlite_messages() is True
