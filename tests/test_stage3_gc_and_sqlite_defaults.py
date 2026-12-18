"""Tests for Stage 3: batched detach_many, storage_migration lock-hold fast-paths, and default SQLite execution/worker stores."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3

import pytest

from amplifier_web import execution_store, resource_files, resource_roots, storage_migration, worker_store
from amplifier_web.service import AppService


def test_detach_many_matches_detach_across_chunks_and_calls_root_once(tmp_path: Path, monkeypatch):
    db = sqlite3.connect(tmp_path / "app.sqlite3")
    db.execute("CREATE TABLE state_resources (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
    identities: list[str] = []
    for i in range(620):  # Spans 2 IN(...) chunks (> 500)
        ref = resource_files.put(db, {"n": i, "payload": f"row-{i}"})
        identities.append(ref["$resource"])
    db.commit()

    root_calls = 0
    real_root = resource_files.root

    def counted_root(conn):
        nonlocal root_calls
        root_calls += 1
        return real_root(conn)

    monkeypatch.setattr(resource_files, "root", counted_root)
    # Include duplicates to verify deduplication.
    batched = resource_files.detach_many(db, [*identities, identities[0], identities[-1]])
    assert root_calls == 1
    assert len(batched) == 620
    assert batched[identities[0]] == resource_files.detach(db, identities[0])
    assert batched[identities[-1]] == resource_files.detach(db, identities[-1])
    assert resource_files.detach_many(db, []) == {}

    # Rejects invalid hex and missing identities identically to detach().
    with pytest.raises(ValueError, match="Invalid state resource"):
        resource_files.detach_many(db, ["not-a-hex-id"])
    with pytest.raises(ValueError, match="unavailable"):
        resource_files.detach_many(db, ["f" * 64])
    db.close()


async def test_storage_migration_skips_redundant_capture_and_revalidates_on_concurrent_change(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(storage_migration, "maintenance", lambda _service: None)
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        session = app._session()
        sid = session["id"]
        # Seed a few resource-backed records.
        kept = resource_files.put(app.db, {"keep": True})
        orphan = resource_files.put(app.db, {"orphan": True})
        session["customAttachment"] = kept
        app._save_changes(sessions={sid})
        app.db.commit()

        # 1. Idle fast-path: zero writes during walk -> capture() runs once and
        #    finish() skips redundant full sources re-detach while pruning orphan!
        capture_calls = 0
        detach_many_calls: list[int] = []
        real_capture = resource_roots.capture
        real_detach_many = resource_files.detach_many

        def counted_capture(conn):
            nonlocal capture_calls
            capture_calls += 1
            return real_capture(conn)

        def counted_detach_many(conn, ids):
            items = list(ids)
            detach_many_calls.append(len(items))
            return real_detach_many(conn, items)

        monkeypatch.setattr(resource_roots, "capture", counted_capture)
        monkeypatch.setattr(resource_files, "detach_many", counted_detach_many)
        await storage_migration._maintenance_async(app)
        assert capture_calls == 1
        # Only the walk batch called detach_many (NOT a redundant full re-detach inside finish()).
        assert len(detach_many_calls) == 1
        assert app.db.execute("SELECT 1 FROM state_resources WHERE id=?", (kept["$resource"],)).fetchone() is not None
        assert app.db.execute("SELECT 1 FROM state_resources WHERE id=?", (orphan["$resource"],)).fetchone() is None

        # 2. External concurrent mutation to state_resources mid-walk MUST trigger
        #    full revalidation inside finish() and fail closed (never delete live data)!
        orphan2 = resource_files.put(app.db, {"orphan": 2})
        app.db.commit()
        injected = False

        def mutating_detach_many(conn, ids):
            nonlocal injected
            res = real_detach_many(conn, ids)
            if not injected and kept["$resource"] in res:
                injected = True
                # External connection mutates state_resources -> bumps PRAGMA data_version!
                ext = sqlite3.connect(tmp_path / "app" / "app.sqlite3")
                try:
                    ext.execute(
                        "UPDATE state_resources SET value=? WHERE id=?",
                        (json.dumps({"$blob": "tampered"}), kept["$resource"]),
                    )
                    ext.commit()
                finally:
                    ext.close()
            return res

        monkeypatch.setattr(resource_files, "detach_many", mutating_detach_many)
        await storage_migration._maintenance_async(app)
        assert injected is True
        assert app._resource_scan_status.get("reason") == "resource-index-changed"
        # Because revalidation failed closed on resource-index-changed, orphan2 was NOT deleted!
        assert app.db.execute("SELECT 1 FROM state_resources WHERE id=?", (orphan2["$resource"],)).fetchone() is not None
    finally:
        await app.close()


async def test_storage_migration_witness_catches_same_connection_ddl(tmp_path: Path, monkeypatch):
    """Same-connection DROP+RENAME of a durable root table bumps schema_version and preserves newly rooted resources."""
    monkeypatch.setattr(storage_migration, "maintenance", lambda _service: None)
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        session = app._session()
        sid = session["id"]
        kept = resource_files.put(app.db, {"keep": True})
        ddl_target = resource_files.put(app.db, {"ddl-protected": True})
        session["customAttachment"] = kept
        app._save_changes(sessions={sid})
        app.db.execute("CREATE TABLE IF NOT EXISTS client_views (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        app.db.execute("CREATE TABLE _ddl_staging (id TEXT PRIMARY KEY, value TEXT NOT NULL)")
        app.db.execute("INSERT INTO _ddl_staging VALUES (?, ?)", ("ddl-root", json.dumps({"ref": ddl_target})))
        app.db.commit()

        real_detach_many = resource_files.detach_many
        ddl_injected = False

        def ddl_detach_many(conn, ids):
            nonlocal ddl_injected
            res = real_detach_many(conn, ids)
            if not ddl_injected and kept["$resource"] in res:
                ddl_injected = True
                conn.execute("DROP TABLE client_views")
                conn.execute("ALTER TABLE _ddl_staging RENAME TO client_views")
            return res

        monkeypatch.setattr(resource_files, "detach_many", ddl_detach_many)
        await storage_migration._maintenance_async(app)
        assert ddl_injected is True
        assert app.db.execute("SELECT 1 FROM state_resources WHERE id=?", (ddl_target["$resource"],)).fetchone() is not None
    finally:
        await app.close()


async def test_sqlite_execution_and_worker_stores_enabled_by_default_with_json_opt_out(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AMPLIFIER_EXECUTION_STORE", raising=False)
    monkeypatch.delenv("AMPLIFIER_WORKER_STORE", raising=False)
    assert execution_store.use_sqlite_execution() is True
    assert worker_store.use_sqlite_workers() is True

    monkeypatch.setenv("AMPLIFIER_EXECUTION_STORE", "")
    monkeypatch.setenv("AMPLIFIER_WORKER_STORE", "")
    assert execution_store.use_sqlite_execution() is True
    assert worker_store.use_sqlite_workers() is True

    for opt_out in ("json", "0", "false", "off", "legacy", "disabled", "JSON"):
        monkeypatch.setenv("AMPLIFIER_EXECUTION_STORE", opt_out)
        monkeypatch.setenv("AMPLIFIER_WORKER_STORE", opt_out)
        assert execution_store.use_sqlite_execution() is False
        assert worker_store.use_sqlite_workers() is False

    # End-to-end default AppService uses SQLite for BOTH execution (v3) and large workers (v1),
    # bumps storage_layout.version == 2, and preserves borrowed worker edits without view.json bloat.
    monkeypatch.delenv("AMPLIFIER_EXECUTION_STORE", raising=False)
    monkeypatch.delenv("AMPLIFIER_WORKER_STORE", raising=False)
    app = AppService(tmp_path / "app", workspace=tmp_path)
    try:
        await app.dispatch("session.create", {})
        session = app._session()
        sid = session["id"]
        session["execution"] = {
            "currentTurnId": "t1",
            "turns": [{"id": "t1", "phase": "completed"}],
            "nodes": [
                {"id": f"n-{i}", "kind": "tool", "phase": "completed", "turnId": "t1", "output": "x" * 2048}
                for i in range(12)
            ],
            "retiredUsageNodes": [],
        }
        session["workers"] = [
            {"id": f"w-{i}", "status": "completed", "report": {"text": "payload " * 256}} for i in range(12)
        ]
        borrowed = session["workers"][-1]["report"]
        app._save_changes(sessions={sid})
        app._state["selectedSessionId"] = None
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)
        app.cold_display.retire(force=True)
        assert app.db.execute("SELECT MAX(version) FROM storage_layout").fetchone()[0] == 2
        assert app.db.execute("SELECT COUNT(*) FROM execution_rows WHERE session_id=?", (sid,)).fetchone()[0] >= 12
        assert app.db.execute("SELECT COUNT(*) FROM session_worker_rows WHERE session_id=?", (sid,)).fetchone()[0] == 12

        borrowed["text"] = "updated-borrowed-report"
        app._save_changes(sessions={sid})
        loaded = app.db.execute(
            "SELECT value FROM session_worker_rows WHERE session_id=? AND value LIKE '%w-11%'",
            (sid,),
        ).fetchone()
        assert loaded is not None and "updated-borrowed-report" in loaded[0]
    finally:
        await app.close()
