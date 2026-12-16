"""Regression tests for Stage 2A.0 zero-format-change quick wins and downgrade fence."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from amplifier_web import consumer_adoption
from amplifier_web.cold_display import MARKER, ColdRecord, cold_snapshot
from amplifier_web.resource_files import ReferenceEdges, detach, put
from amplifier_web.service import AppService
from amplifier_web.storage_migration import (
    STORAGE_LAYOUT_SUPPORTED_VERSION,
    check_storage_layout,
    close_maintenance,
)
from test_service import Runtime


def test_storage_layout_downgrade_refusal_blocks_before_schema_mutation(tmp_path: Path):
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


def test_persistent_reference_edges_survives_restart_and_invalidates_on_change(tmp_path: Path):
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

            # Touching the artifact file mtime invalidates the cached stat signature.
            blob_path = app.data_dir / "artifacts" / f"{parent['$resource']}.json"
            st = blob_path.stat()
            os.utime(blob_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
            restarted.entries.clear()
            assert restarted.read(src_parent) == edges_parent
            assert restarted.misses == 1
            assert restarted.bytes_read > 0
        finally:
            restarted.close()
    finally:
        app.db.close()


def test_cold_snapshot_preserves_cold_fields_without_hydrating(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        exec_ref = put(app.db, {"turns": [{"id": "t1"}], "nodes": [{"id": "n1", "pad": "z" * 20000}]})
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
        snap = cold_snapshot(row)
        assert isinstance(snap, ColdRecord)
        # Neither original nor snapshot should have hydrated 'execution' from disk.
        assert not dict.__contains__(row, "execution")
        assert not dict.__contains__(snap, "execution")
        # Resident edits on snapshot stay isolated from live row.
        snap["title"] = "Mutated"
        snap["messages"].append({"id": "m2", "role": "assistant", "text": "hi"})
        assert row["title"] == "Cold Chat"
        assert len(row["messages"]) == 1
        # Reading 'execution' on the snapshot still transparently loads from SQLite.
        assert snap["execution"]["turns"][0]["id"] == "t1"
        assert not dict.__contains__(row, "execution")
    finally:
        app.db.close()


async def test_fresh_client_attach_strips_transient_editor_drafts(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        app._state["view"]["moduleEditor"] = {"name": "huge", "text": "x" * 30_000}
        app._state["view"]["themeDraft"] = {"accent": "#123456"}
        app.clients.attach("fresh-client")
        fresh_view = app.clients.records["fresh-client"]["view"]
        assert "moduleEditor" not in fresh_view
        assert "themeDraft" not in fresh_view

        # Resuming a client that explicitly owns an active moduleEditor preserves it.
        fresh_view["moduleEditor"] = {"name": "owned", "text": "local-edit"}
        app.clients.attach("resumed-client", resume="fresh-client")
        assert app.clients.records["resumed-client"]["view"]["moduleEditor"]["text"] == "local-edit"
    finally:
        await close_maintenance(app)
        app.db.close()
