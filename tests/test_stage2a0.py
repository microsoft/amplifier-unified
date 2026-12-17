"""Regression tests for Stage 2A.0 zero-format-change quick wins and downgrade fence."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from amplifier_web import access_mode, consumer_adoption, release_channel_settings, reset
from amplifier_web.cold_display import MARKER, ColdRecord, cold_snapshot
from amplifier_web.execution import ensure_turn
from amplifier_web.execution_working_set import working
from amplifier_web.resource_files import ReferenceEdges, detach, put
from amplifier_web.service import AppService
from amplifier_web.storage_layout import STORAGE_LAYOUT_SUPPORTED_VERSION, check_storage_layout
from amplifier_web.storage_migration import close_maintenance
from test_service import Runtime


def test_storage_layout_downgrade_refusal_blocks_all_openers_without_mutation(tmp_path: Path):
    assert reset._STORAGE_LAYOUT_SUPPORTED_VERSION == STORAGE_LAYOUT_SUPPORTED_VERSION
    data_dir = tmp_path / "future-host"
    data_dir.mkdir(mode=0o700)
    db_path = data_dir / "app.sqlite3"
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE storage_layout(version INTEGER NOT NULL)")
    db.execute("INSERT INTO storage_layout VALUES (?)", (STORAGE_LAYOUT_SUPPORTED_VERSION + 1,))
    db.commit()
    db.close()

    with pytest.raises(RuntimeError, match="requires a newer amplifier-unified release"):
        AppService(data_dir, workspace=tmp_path, runtime=Runtime())

    backup_dir = tmp_path / "reset-backup"
    backup_dir.mkdir(mode=0o700)
    with pytest.raises(RuntimeError, match="requires a newer amplifier-unified release"):
        reset.reset_update_state(data_dir, backup_dir)

    with pytest.raises(RuntimeError, match="requires a newer amplifier-unified release"):
        release_channel_settings._saved_settings(db_path)

    with pytest.raises(RuntimeError, match="requires a newer amplifier-unified release"):
        access_mode.read_mode(data_dir, str(tmp_path), "s-1")

    # Verify zero tables were created or mutated before refusal.
    verify = sqlite3.connect(db_path)
    try:
        tables = [r[0] for r in verify.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        assert tables == ["storage_layout"]
    finally:
        verify.close()

    if os.name != "nt":
        with pytest.raises(RuntimeError, match="requires a newer amplifier-unified release"):
            consumer_adoption._database(data_dir)


def test_storage_layout_accepts_supported_and_legacy_versions(tmp_path: Path):
    db = sqlite3.connect(tmp_path / "ok.sqlite3")
    try:
        assert check_storage_layout(db) == 0
        db.execute("CREATE TABLE storage_layout(version INTEGER NOT NULL)")
        db.execute("INSERT INTO storage_layout VALUES (?)", (STORAGE_LAYOUT_SUPPORTED_VERSION,))
        db.commit()
        assert check_storage_layout(db) == STORAGE_LAYOUT_SUPPORTED_VERSION
    finally:
        db.close()


def test_persistent_reference_edges_restart_tamper_overflow_and_drop(tmp_path: Path, monkeypatch):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        leaf = put(app.db, {"payload": "leaf-data-" + ("x" * 20000)})
        parent = put(app.db, {"child": leaf, "pad": "y" * 20000})
        app.db.commit()

        cache_path = app.data_dir / "reference-edges.sqlite3"
        src_parent = detach(app.db, parent["$resource"])
        src_leaf = detach(app.db, leaf["$resource"])

        first = ReferenceEdges(cache_path=cache_path)
        try:
            edges_parent = first.read(src_parent)
            edges_leaf = first.read(src_leaf)
            first.flush()
            assert leaf["$resource"] in edges_parent
            assert edges_leaf == ()
            assert first.misses == 2
            assert first.bytes_read > 0
        finally:
            first.close()

        # Simulate a fresh cold process restart: zero body bytes should be read!
        restarted = ReferenceEdges(cache_path=cache_path)
        try:
            assert restarted.read(src_parent) == edges_parent
            assert restarted.read(src_leaf) == ()
            assert restarted.hits == 2
            assert restarted.misses == 0
            assert restarted.bytes_read == 0

            # Tampering with cached edges ('[]') must fail integrity verification
            # and fall back to reading the authoritative parent blob.
            tamper = sqlite3.connect(cache_path)
            tamper.execute("UPDATE reference_edges SET edges='[]' WHERE id=?", (parent["$resource"],))
            tamper.commit()
            tamper.close()
            restarted.entries.clear()
            assert restarted.read(src_parent) == edges_parent
            assert restarted.misses == 1
            assert restarted.bytes_read > 0

            # Touching the artifact file mtime invalidates the cached stat signature.
            blob_path = app.data_dir / "artifacts" / f"{parent['$resource']}.json"
            st = blob_path.stat()
            os.utime(blob_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            restarted.entries.clear()
            assert restarted.read(src_parent) == edges_parent
            assert restarted.misses == 2

            # Unsigned 64-bit Windows/POSIX file IDs >= 2**63 must never raise OverflowError.
            from amplifier_web import resource_files as rf

            huge_sig = (1, (1 << 63) + 42, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
            monkeypatch.setattr(rf, "detached_signature", lambda _src: huge_sig)
            restarted.entries.clear()
            assert restarted.read(src_parent) == edges_parent
            restarted.flush()
            restarted.entries.clear()
            before_hits = restarted.hits
            assert restarted.read(src_parent) == edges_parent
            assert restarted.hits == before_hits + 1

            # drop_ids removes pruned entries cleanly.
            restarted.drop_ids([leaf["$resource"]])
            check = sqlite3.connect(cache_path)
            assert check.execute("SELECT 1 FROM reference_edges WHERE id=?", (leaf["$resource"],)).fetchone() is None
            check.close()
        finally:
            restarted.close()
    finally:
        app.db.close()


def test_cold_snapshot_preserves_cold_fields_and_working_execution_overlay(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        exec_ref = put(app.db, {"currentTurnId": "old", "turns": [{"id": "old", "phase": "completed"}],
                                "nodes": [{"id": "n1", "turnId": "old", "pad": "z" * 20000}],
                                "retiredUsageNodes": []})
        exec_ref["executionProjection"] = 1
        app.db.commit()
        row = ColdRecord(
            {
                "id": "s-cold",
                "title": "Cold Chat",
                "messages": [{"id": "m1", "role": "user", "text": "hello"}],
                MARKER: {"execution": exec_ref},
            },
            app.db,
        )
        # Attach a live WorkingExecution overlay with a brand-new uncommitted turn.
        owner = working(row)
        assert owner is not None
        ensure_turn(row, "new-turn", "follow up")
        assert not dict.__contains__(row, "execution")

        snap = cold_snapshot(row)
        assert isinstance(snap, ColdRecord)
        assert not dict.__contains__(row, "execution")
        assert not dict.__contains__(snap, "execution")
        assert getattr(snap, "_working_execution", None) is not None
        assert snap._working_execution is not row._working_execution

        # Snapshot observes the new uncommitted turn without mutating the live row.
        assert snap["execution"]["currentTurnId"] == "new-turn"
        assert any(t["id"] == "new-turn" for t in snap["execution"]["turns"])
        assert not dict.__contains__(row, "execution")

        # Resident edits on snapshot stay isolated from live row.
        snap["title"] = "Mutated"
        snap["messages"].append({"id": "m2", "role": "assistant", "text": "hi"})
        assert row["title"] == "Cold Chat"
        assert len(row["messages"]) == 1
    finally:
        app.db.close()


async def test_fresh_client_attach_strips_transient_drafts_after_first_migration(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        app._state["view"]["moduleEditor"] = {"name": "huge", "text": "x" * 30_000}
        app._state["view"]["themeDraft"] = {"accent": "#123456"}
        app._state["view"]["newSessionDraft"] = {"workspace": str(tmp_path), "bundle": "b1"}
        app._state["view"]["newChatText"] = "legacy unsent"

        # First migration preserves pre-client draft configuration.
        app.clients.attach("first-migrated")
        assert app.clients.records["first-migrated"]["view"].get("newSessionDraft") == {
            "workspace": str(tmp_path), "bundle": "b1"
        }

        # Subsequent fresh clients strip transient editor/draft keys before copying.
        app.clients.attach("fresh-client")
        fresh_view = app.clients.records["fresh-client"]["view"]
        assert "moduleEditor" not in fresh_view
        assert "themeDraft" not in fresh_view
        assert "newSessionDraft" not in fresh_view
        assert "newChatText" not in fresh_view

        # Resuming a client that explicitly owns an active moduleEditor preserves it.
        fresh_view["moduleEditor"] = {"name": "owned", "text": "local-edit"}
        app.clients.attach("resumed-client", resume="fresh-client")
        assert app.clients.records["resumed-client"]["view"]["moduleEditor"]["text"] == "local-edit"
    finally:
        await close_maintenance(app)
        app.db.close()
