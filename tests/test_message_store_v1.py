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


def test_valid_json_corruption_refused_on_read_and_repaired_on_resave(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-corrupt"
        messages = [_make_message(i) for i in range(10)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()

        # Tamper row 0 with syntactically valid JSON of identical length while keeping row_hash unchanged.
        orig_val = app.db.execute(
            "SELECT value FROM session_message_rows WHERE session_id=? AND seq=0", (sid,)
        ).fetchone()[0]
        tampered = orig_val.replace("message-0-", "TAMPERD-0-", 1)
        assert len(tampered.encode("utf-8")) == len(orig_val.encode("utf-8"))
        app.db.execute(
            "UPDATE session_message_rows SET value=? WHERE session_id=? AND seq=0",
            (tampered, sid),
        )
        app.db.commit()

        with pytest.raises(ValueError, match="display payload changed"):
            message_store.load_messages(app.db, ref, owner=sid)

        src = message_store.detach(app.db, ref, owner=sid)
        with pytest.raises(ValueError, match="display payload changed"):
            message_store.read_detached_window(src, app.history.windows.reader, session_id=sid, fence=0, limit=10)
        with pytest.raises(ValueError, match="display payload changed"):
            list(message_store.iter_detached_rows(src))

        # Re-syncing the original canonical messages detects stored tamper and repairs it cleanly.
        ref2 = message_store.sync_messages(app.db, sid, messages, existing_ref=ref)
        app.db.commit()
        assert message_store.load_messages(app.db, ref2, owner=sid) == messages
    finally:
        app.db.close()


def test_window_bounds_object_depth_missing_id_invalid_cursor_and_raw_limit(tmp_path: Path, monkeypatch):
    from amplifier_web import saved_message_window

    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-bounds"
        # 1. Deeply nested JSON (70 levels) produces an object_limit gap rather than bypassing _bounded_json.
        nested: dict = {"leaf": "ok"}
        for _ in range(70):
            nested = {"n": nested}
        messages = [
            _make_message(0),
            {"id": "deep", "role": "assistant", "text": "deep", "nested": nested},
            _make_message(2),
        ]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()
        src = message_store.detach(app.db, ref, owner=sid)
        page = message_store.read_detached_window(src, app.history.windows.reader, session_id=sid, fence=0, limit=10)
        assert [m["id"] for m in page["items"]] == ["m-0", "m-2"]
        assert page["unavailableRanges"] == [{"start": 1, "end": 2, "reason": "object_limit"}]

        # 2. Invalid/forged cursor raises ValueError (never internal _Invalid) and owner mismatch fails loud.
        with pytest.raises(ValueError, match="cursor is no longer valid"):
            message_store.read_detached_window(
                src, app.history.windows.reader, session_id=sid, fence=0, before="not-a-valid-token", limit=5,
            )
        with pytest.raises(ValueError, match="different owner"):
            message_store.read_detached_window(
                src, app.history.windows.reader, session_id="wrong-owner", fence=0, limit=5,
            )

        # 3. Missing message ID is rejected cleanly.
        sid_noid = "sess-noid"
        ref_noid = message_store.sync_messages(app.db, sid_noid, [{"role": "user", "text": "no id"}])
        app.db.commit()
        src_noid = message_store.detach(app.db, ref_noid, owner=sid_noid)
        with pytest.raises(ValueError, match="Invalid saved message identity"):
            message_store.read_detached_window(
                src_noid, app.history.windows.reader, session_id=sid_noid, fence=0, limit=5,
            )

        # 4. 600 oversized rows with limit=1 must stop at RAW_LIMIT (512) instead of scanning all 600.
        monkeypatch.setattr(message_store, "MAX_RECORD", 10)
        monkeypatch.setattr(message_store, "MAX_BYTES", 1024 * 1024)
        sid_many = "sess-many-oversized"
        many = [_make_message(i, payload_chars=20) for i in range(600)]
        ref_many = message_store.sync_messages(app.db, sid_many, many)
        app.db.commit()
        src_many = message_store.detach(app.db, ref_many, owner=sid_many)
        page_many = message_store.read_detached_window(
            src_many, app.history.windows.reader, session_id=sid_many, fence=0, limit=1,
        )
        assert page_many["items"] == []
        assert len(page_many["unavailableRanges"]) == saved_message_window.RAW_LIMIT
        assert page_many["hasEarlier"] is True
        assert page_many["before"] is not None
    finally:
        app.db.close()


def test_detached_generation_fence_enforced_across_windows_media_and_diagnostics(tmp_path: Path):
    from amplifier_web import media_message_identity, work_diagnostics

    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-alt-fences"
        messages = [_make_message(i) for i in range(10)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()

        row = ColdRecord({"id": sid, MARKER: {"messages": ref}}, app.db)
        det = detached(row)

        # Advance generation to 2 with same count.
        messages[0]["text"] = "gen-2-updated"
        message_store.sync_messages(app.db, sid, messages, existing_ref=ref)
        app.db.commit()

        # TranscriptWindows._cold_source must honor det's generation fence (fail loud, never return gen 2).
        with pytest.raises(ValueError, match="changed during selection"):
            app.history.windows._cold_source(det)
        # work_diagnostics.export_session must mark messages unavailable on stale detached generation.
        exported = work_diagnostics.export_session(app, det)
        assert "messages" in exported["exportAvailability"]["unavailableFields"]
        assert "messages" not in exported
        # media_message_identity.detached enforces session owner match AND detached generation fence.
        with pytest.raises(ValueError, match="different owner"):
            media_message_identity.detached(app.db, {"id": "other-session", "coldMessages": ref})
        stale_snap = media_message_identity.snapshot(det, "m-0")
        assert stale_snap["coldMessagesGeneration"] == 1
        with pytest.raises(ValueError, match="changed during selection"):
            media_message_identity.detached(app.db, stale_snap)
    finally:
        app.db.close()


def test_peer_originals_and_in_memory_db_streaming_budget(tmp_path: Path):
    import sqlite3

    from amplifier_web.peer_originals import PeerOriginals

    # Exercise :memory: DB inline_rows path + PeerOriginals byte budget enforcement.
    mem = sqlite3.connect(":memory:")
    try:
        sid = "sess-mem"
        msgs = [
            {"id": f"m-{i}", "role": "user", "via": "peer", "inputId": f"in-{i}", "text": "a" * 300}
            for i in range(10)
        ]
        ref = message_store.sync_messages(mem, sid, msgs)
        mem.commit()
        src = message_store.detach(mem, ref, owner=sid)
        assert src.db_path is None and src.inline_rows is not None
        assert list(message_store.iter_detached_rows(src)) == msgs

        originals = PeerOriginals()
        proof = originals.cold(src, [msgs[0]])
        assert proof.originals["m-0"]["id"] == "m-0"
        assert proof.id_counts["m-0"] == 1

        # Enforcing a tight scan byte budget refuses cleanly before materializing all rows.
        tight = PeerOriginals(max_scan_bytes=500)
        with pytest.raises(ValueError, match="byte budget"):
            tight.cold(src, [msgs[0]])
    finally:
        mem.close()


def test_failed_retirement_rollback_keeps_hot_messages_and_allows_retry(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        row = app._new_session({"workspace": str(tmp_path)})
        sid = row["id"]
        row["messages"] = [_make_message(i, payload_chars=400) for i in range(60)]
        expected = copy.deepcopy(row["messages"])
        app._state["sessions"].append(row)
        app._publish(session_ids={sid})
        app._state["selectedSessionId"] = None
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)

        def fail_save(**kwargs):
            raise OSError("injected save fault")

        with monkeypatch.context() as patch:
            patch.setattr(app, "_save", fail_save)
            with pytest.raises(OSError, match="injected save fault"):
                app.cold_display.retire(force=True)
        # Resident messages survived intact and rollback left DB clean.
        assert dict.__contains__(row, "messages")
        assert row["messages"] == expected
        assert not app.db.in_transaction

        # Retry succeeds cleanly.
        assert sid in app.cold_display.retire(force=True)
        assert not dict.__contains__(row, "messages")
        assert message_store.is_sqlite_reference(dict.get(row, MARKER)["messages"])
        assert row["messages"] == expected
    finally:
        app.db.close()


def test_concurrent_writer_cannot_defeat_window_byte_budget_under_mvcc_snapshot(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-mvcc"
        messages = [_make_message(i, payload_chars=20) for i in range(5)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()
        src = message_store.detach(app.db, ref, owner=sid)

        # Inject a concurrent writer replacing row 4 with an oversized 9 MiB message right after
        # the read-only MVCC snapshot begins; the pinned snapshot must still read only the small
        # committed row (never transferring 9 MiB) and then fail loud on the post-snapshot check.
        real_open = message_store._open_readonly
        mutated = False
        max_seen_bytes = 0
        real_decode = message_store._decode_window_row

        def spy_decode(seq, byte_len, row_hash, text):
            nonlocal mutated, max_seen_bytes
            if text is not None:
                max_seen_bytes = max(max_seen_bytes, len(text.encode("utf-8")))
            if not mutated:
                mutated = True
                bigger = copy.deepcopy(messages)
                bigger[-1]["text"] = "Z" * (9 * 1024 * 1024)
                message_store.sync_messages(app.db, sid, bigger, existing_ref=ref)
                app.db.commit()
            return real_decode(seq, byte_len, row_hash, text)

        monkeypatch.setattr(message_store, "_open_readonly", real_open)
        monkeypatch.setattr(message_store, "_decode_window_row", spy_decode)

        with pytest.raises(ValueError, match="changed during selection"):
            message_store.read_detached_window(
                src, app.history.windows.reader, session_id=sid, fence=0, limit=5,
            )
        assert mutated is True
        assert max_seen_bytes < 1024, "MVCC read snapshot must never transfer concurrent 9 MiB replacement"
    finally:
        app.db.close()


def test_over_8mib_cold_sqlite_history_resolves_media_aliases_and_chat_references(tmp_path: Path):
    import hashlib

    from amplifier_web.automatic_history import display_identity
    from amplifier_web.chat_references import qualified_bindings
    from amplifier_web.media_saved_aliases import SavedAliases

    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-large-media"
        session_meta = {
            "id": sid,
            "nativeIdentity": sid,
            "nativeProject": "proj-large",
            "historyManaged": False,
            "nativeRevision": [1, 1],
        }
        target_text = "Verified assistant answer in a >8 MiB history."
        canonical_id = display_identity(session_meta, 0, "assistant", target_text)
        # Build ~9.5 MiB total saved SQLite messages (> 8 MiB MAX_BYTES).
        messages = [
            {"id": "web-alias-0", "role": "assistant", "nativeIndex": 0, "text": target_text},
            *[_make_message(i + 1, payload_chars=256 * 1024) for i in range(38)],
        ]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()
        src = message_store.detach(app.db, ref, owner=sid)

        facts = [(canonical_id, "assistant", True, 0, None, canonical_id)]
        aliases = SavedAliases()
        fact, sig = aliases.resolve(src, session_meta, "web-alias-0", [1, 1], facts)
        assert fact == facts[0]
        assert sig == src.signature

        proof = {
            "snapshot": {"rows": []},
            "fact": fact,
            "detached": src,
            "signature": sig,
            "residentClaimants": [],
        }
        bindings = qualified_bindings(proof)
        assert bindings["web-alias-0"] == hashlib.sha256(target_text.encode()).hexdigest()
    finally:
        app.db.close()


def test_stray_row_repaired_on_sync_and_non_int_byte_len_raises_value_error(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-stray"
        messages = [_make_message(i) for i in range(4)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()

        # Inject a stray row beyond row_count and verify _sync_in_place repairs it unconditionally.
        app.db.execute(
            "INSERT INTO session_message_rows(session_id, seq, message_id, row_hash, byte_len, value) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (sid, 9, "stray", "0" * 32, 2, "{}"),
        )
        app.db.commit()
        ref2 = message_store.sync_messages(app.db, sid, messages, existing_ref=ref)
        app.db.commit()
        assert app.db.execute("SELECT COUNT(*) FROM session_message_rows WHERE session_id=?", (sid,)).fetchone()[0] == 4
        assert message_store.load_messages(app.db, ref2, owner=sid) == messages

        # Tampering byte_len to a non-int raises ValueError (never TypeError).
        src = message_store.detach(app.db, ref2, owner=sid)
        bad_src = message_store.SqliteMessageSource(
            db_path=None, session_id=sid, incarnation=src.incarnation,
            generation=src.generation, row_count=1,
            inline_rows=((0, "bad", "0" * 32, "{}"),),  # type: ignore[arg-type]
        )
        with pytest.raises(ValueError, match="display payload changed"):
            list(message_store.iter_detached_rows(bad_src))
    finally:
        app.db.close()


def test_writer_between_metadata_and_body_reads_cannot_tear_the_window(tmp_path: Path, monkeypatch):
    """Discriminating MVCC test: writer commits strictly between metadata SELECT and body SELECT."""
    class _Rows:
        def __init__(self, rows):
            self._rows = rows

        def fetchall(self):
            return self._rows

    class _RacingConnection:
        def __init__(self, con, race):
            self._con, self._race, self.bodies = con, race, []

        def execute(self, sql, *args):
            rows = self._con.execute(sql, *args)
            if "LENGTH(CAST(value AS BLOB)), row_hash" in sql and self._race is not None:
                rows = _Rows(rows.fetchall())
                race, self._race = self._race, None
                race()  # concurrent committed writer lands after metadata, before bodies
            elif "CASE WHEN LENGTH" in sql:
                rows = _Rows(rows.fetchall())
                self.bodies.extend(text for _, text in rows.fetchall() if isinstance(text, str))
            return rows

        def rollback(self):
            self._con.rollback()

        def close(self):
            self._con.close()

    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-mvcc-race"
        messages = [_make_message(i, payload_chars=20) for i in range(5)]
        ref = message_store.sync_messages(app.db, sid, messages)
        app.db.commit()
        src = message_store.detach(app.db, ref, owner=sid)

        def race():
            bigger = copy.deepcopy(messages)
            bigger[-1]["text"] = "Z" * (3 * 1024 * 1024)
            message_store.sync_messages(app.db, sid, bigger, existing_ref=ref)
            app.db.commit()

        opened = []
        real_open = message_store._open_readonly

        def racing_open(path):
            opened.append(_RacingConnection(real_open(path), race))
            return opened[-1]

        monkeypatch.setattr(message_store, "_open_readonly", racing_open)
        with pytest.raises(ValueError, match="changed during selection"):
            message_store.read_detached_window(
                src, app.history.windows.reader, session_id=sid, fence=0, limit=5,
            )
        assert opened and opened[0].bodies, "body phase must have run after the concurrent commit"
        assert max(len(text.encode("utf-8")) for text in opened[0].bodies) < 1024
    finally:
        app.db.close()

