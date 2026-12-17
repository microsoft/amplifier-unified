"""Tests and regression coverage for Stage 2A.2 keyed SQLite worker store (workerProjection == 1)."""
from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest

from amplifier_web import browser_detail, managed_deletion, work_diagnostics, worker_store
from amplifier_web.cold_display import MARKER, ColdRecord, cold_snapshot, detached, load, materialize
from amplifier_web.service import AppService
from amplifier_web.state_records import save_working
from test_service import Runtime


@pytest.fixture
def sqlite_workers_enabled():
    worker_store.set_enabled(True)
    try:
        yield
    finally:
        worker_store.set_enabled(None)


def _make_worker(idx: int, *, status: str = "completed", payload_kb: int = 1) -> dict:
    return {
        "id": f"w-{idx}",
        "name": f"worker-{idx}",
        "status": status,
        "summary": f"summary-{idx}-" + ("x" * (payload_kb * 1024)),
        "reportReceipts": [{"id": f"r-{idx}", "text": "report-" + ("y" * 256)}],
    }


def test_worker_store_diff_sync_unchanged_update_truncate_and_incarnation(tmp_path: Path, sqlite_workers_enabled):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-workers"
        workers = [_make_worker(i, status="running" if i == 0 else "completed") for i in range(20)]
        ref1 = worker_store.sync_workers(app.db, sid, workers)
        app.db.commit()
        assert ref1["workerProjection"] == 1
        assert ref1["$sqliteWorkers"] == sid
        assert ref1["incarnation"] == 1
        assert ref1["count"] == 20 and ref1["activeCount"] == 1
        assert worker_store.load_workers(app.db, ref1, owner=sid) == workers

        # Syncing identical workers performs 0 SQLite changes and keeps generation == 1.
        gen1 = worker_store.current_generation(app.db, ref1, owner=sid)
        changes_before = app.db.total_changes
        ref_same = worker_store.sync_workers(app.db, sid, workers, existing_ref=ref1)
        app.db.commit()
        assert ref_same == ref1
        assert app.db.total_changes == changes_before
        assert worker_store.current_generation(app.db, ref_same, owner=sid) == gen1

        # Updating 1 worker writes only 1 worker row + 1 metadata row.
        changes_before = app.db.total_changes
        workers[0]["status"] = "completed"
        workers[0]["summary"] = "updated-summary"
        ref2 = worker_store.sync_workers(app.db, sid, workers, existing_ref=ref1)
        app.db.commit()
        assert app.db.total_changes - changes_before == 2
        assert ref2["incarnation"] == 1 and ref2["activeCount"] == 0
        assert worker_store.current_generation(app.db, ref2, owner=sid) == gen1 + 1
        assert worker_store.load_workers(app.db, ref2, owner=sid)[0]["summary"] == "updated-summary"

        # Truncating workers removes tail rows cleanly.
        workers_short = workers[:5]
        ref3 = worker_store.sync_workers(app.db, sid, workers_short, existing_ref=ref2)
        app.db.commit()
        assert ref3["count"] == 5
        assert app.db.execute("SELECT COUNT(*) FROM session_worker_rows WHERE session_id=?", (sid,)).fetchone()[0] == 5
        assert worker_store.load_workers(app.db, ref3, owner=sid) == workers_short

        # Cross-owner read & missing row must fail loud instead of silently succeeding.
        with pytest.raises(ValueError, match="different owner"):
            worker_store.load_workers(app.db, ref3, owner="other-session")
        app.db.execute("DELETE FROM session_worker_rows WHERE session_id=? AND seq=2", (sid,))
        with pytest.raises(ValueError, match="incomplete or out of sequence"):
            worker_store.load_workers(app.db, ref3, owner=sid)
        app.db.rollback()

        # Deleting and re-syncing advances incarnation monotonically so old ref3 fails loud.
        worker_store.delete_session(app.db, sid)
        app.db.commit()
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            worker_store.load_workers(app.db, ref3, owner=sid)
        ref4 = worker_store.sync_workers(app.db, sid, workers_short)
        app.db.commit()
        assert ref4["incarnation"] == 2
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            worker_store.load_workers(app.db, ref3, owner=sid)
    finally:
        app.db.close()


def test_worker_store_rejects_embedded_resources_and_enforces_all_snapshot_generation_fences(
    tmp_path: Path, sqlite_workers_enabled,
):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-wfence"
        bad = [{"id": "w-bad", "blob": ({"$resource": "a" * 64, "bytes": 10},)}]
        with pytest.raises(ValueError, match="embedded \\$resource"):
            worker_store.sync_workers(app.db, sid, bad)

        workers = [_make_worker(i) for i in range(10)]
        ref = worker_store.sync_workers(app.db, sid, workers)
        app.db.commit()

        row = ColdRecord({"id": sid, MARKER: {"workers": ref}}, app.db)
        snap = cold_snapshot(row)
        det = detached(row)
        det_nested = detached(det)

        workers[0]["summary"] = "after-commit"
        worker_store.sync_workers(app.db, sid, workers, existing_ref=ref)
        app.db.commit()

        det_after = detached(det)
        assert snap["workers"][0]["summary"].startswith("summary-0-")
        for stale in (det, det_nested, det_after):
            with pytest.raises(ValueError, match="changed during selection"):
                _ = stale["workers"]
        # cold_snapshot(), deepcopy(), and materialize() must ALSO honor detached generation fence!
        with pytest.raises(ValueError, match="changed during selection"):
            cold_snapshot(det)
        with pytest.raises(ValueError, match="changed during selection"):
            copy.deepcopy(det)
        with pytest.raises(ValueError, match="changed during selection"):
            materialize(det, app.db)
    finally:
        app.db.close()


def test_cold_workers_browser_overlay_and_json_export_parity(tmp_path: Path, sqlite_workers_enabled):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-proj"
        workers = [_make_worker(i, status="completed") for i in range(10)]
        ref = worker_store.sync_workers(app.db, sid, workers)
        app.db.commit()

        cold_row = ColdRecord({"id": sid, "title": "Proj", "messages": [], MARKER: {"workers": ref}}, app.db)
        resident_row = {"id": sid, "title": "Proj", "messages": [], "workers": copy.deepcopy(workers)}

        work_overlay = {"execution": {"nodes": [], "turns": [], "detailsDeferred": True}}
        proj_resident = browser_detail.project(resident_row, work_overlay=work_overlay)
        proj_cold = browser_detail.project(cold_row, work_overlay=work_overlay)
        assert proj_cold.get("workerSummary") == proj_resident.get("workerSummary")
        assert len(proj_cold["workers"]) == len(proj_resident["workers"])
        assert not dict.__contains__(cold_row, "workers"), "browser_detail.project must not hydrate live ColdRecord"

        # JSON export includes SQLite workers cleanly when readable, and reports partial when missing.
        exported = work_diagnostics.export_session(app, cold_row)
        assert exported["exportAvailability"] == {"status": "complete", "unavailableFields": []}
        assert len(exported["workers"]) == 10

        # Dropped/unreadable SQLite worker table (while meta row still exists!) must
        # hit sqlite3.OperationalError and return a clean partial export.
        sid_drop = "sess-proj-drop"
        ref_drop = worker_store.sync_workers(app.db, sid_drop, workers)
        app.db.commit()
        cold_drop = ColdRecord({"id": sid_drop, "title": "Drop", "messages": [], MARKER: {"workers": ref_drop}}, app.db)

        worker_store.delete_session(app.db, sid)
        app.db.commit()
        partial = work_diagnostics.export_session(app, cold_row)
        assert partial["exportAvailability"]["status"] == "partial"
        assert "workers" in partial["exportAvailability"]["unavailableFields"]

        app.db.execute("DROP TABLE session_worker_rows")
        partial_sql = work_diagnostics.export_session(app, cold_drop)
        assert partial_sql["exportAvailability"]["status"] == "partial"
        assert "workers" in partial_sql["exportAvailability"]["unavailableFields"]

        # StatusEmitter._project also degrades cleanly when session_worker_rows is unreadable.
        from amplifier_web.status_emitter import StatusEmitter
        submitted = []
        emitter = StatusEmitter(app, tmp_path / "status")
        emitter.publisher.submit = lambda sid, payload: (submitted.append((sid, payload)) or True)
        app._state["selectedSessionId"] = sid_drop
        app._state["sessions"] = [cold_drop]
        emitter._project({sid_drop})
        assert submitted and submitted[0][0] == sid_drop
        assert submitted[0][1]["now"]["workers"] == []
    finally:
        app.db.close()


def test_cold_workers_malformed_entries_safe_in_browser_projection(tmp_path: Path, sqlite_workers_enabled):
    from amplifier_web import browser_workers, execution
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = "sess-malformed"
        malformed = [
            None,
            {"id": "w-list", "runtimeOwnerId": "own-1", "status": ["unhashable"]},
            _make_worker(0, status="completed"),
        ]
        ref = worker_store.sync_workers(app.db, sid, malformed)
        app.db.commit()
        cold_row = ColdRecord({"id": sid, "title": "Malformed", "messages": [], MARKER: {"workers": ref}}, app.db)
        work_overlay = {"execution": {"nodes": [], "turns": [], "detailsDeferred": True},
                        "workProjection": {"status": "loading", "current": False}}
        proj = browser_detail.project(cold_row, work_overlay=work_overlay)
        assert proj["workerSummary"]["total"] == 3
        browser_workers.recovery_workers(cold_row, [{"observation": {"source": "local-job-recovery", "call_id": "c-1"}}])
        execution._pause_owned_workers(cold_row, "own-1")
    finally:
        app.db.close()


async def test_shared_attachment_in_dormant_sqlite_worker_survives_other_chat_deletion(
    tmp_path: Path, sqlite_workers_enabled, monkeypatch,
):
    if sys.platform == "win32":
        # Pre-existing _check_no_mounts compares DirEntry.stat().st_dev (0 on Windows).
        monkeypatch.setattr(managed_deletion, "_check_no_mounts", lambda *a, **kw: None)
    state_dir = tmp_path / "state"
    att_id = "a" * 32
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Retained Dormant"})
        sid_a = app.state["selectedSessionId"]
        await app.dispatch("session.create", {"title": "Deleted Chat"})
        sid_b = app.state["selectedSessionId"]

        att_dir = state_dir / "attachments"
        att_dir.mkdir(parents=True, exist_ok=True)
        att_file = att_dir / att_id
        att_file.write_bytes(b"shared-upload-bytes")

        sess_a = app._session(sid_a)
        workers_a = [_make_worker(i) for i in range(10)]
        workers_a[0]["reportReceipts"][0]["text"] = f"attachment ref {att_id}"
        sess_a["workers"] = workers_a
        app._publish(session_ids={sid_a})

        sess_b = app._session(sid_b)
        sess_b["messages"].append({"id": "m-b", "role": "user", "text": f"uses {att_id}",
                                   "attachments": [{"id": att_id, "name": "shared.txt"}]})
        app._publish(session_ids={sid_b})
    finally:
        await app.close()

    # Restart so sid_a is dormant (not resident in memory!) and delete sid_b.
    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        preview = managed_deletion.plan(app2, sid_b)
        assert att_id not in preview["attachmentIds"], "Dormant SQLite worker must protect shared attachment"
        assert (state_dir / "attachments" / att_id).is_file()
    finally:
        await app2.close()


async def test_worker_store_end_to_end_persist_rollback_fallback_restart_and_cleanup(
    tmp_path: Path, sqlite_workers_enabled,
):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Workers SQLite Chat"})
        sid = app.state["selectedSessionId"]
        session = app._session(sid)
        session["workers"] = [_make_worker(i, payload_kb=2) for i in range(15)]
        app._publish(session_ids={sid})

        saved_ref = app._session_projection_refs[sid]
        wref = saved_ref.get(MARKER, {}).get("workers")
        assert wref is not None and wref["workerProjection"] == 1 and wref["count"] == 15
        assert app.db.execute("SELECT MAX(version) FROM storage_layout").fetchone()[0] == 2
        assert load(app.db, wref) == session["workers"]

        # Failed _publish after SAVEPOINT must roll back SQLite worker updates atomically!
        gen_before = app.db.execute(
            "SELECT generation FROM session_worker_meta WHERE session_id=?", (sid,)
        ).fetchone()[0]
        from amplifier_web import state_records as sr
        orig_sw = sr.save_working

        def fail_sw(*a, **kw):
            raise RuntimeError("injected worker save failure")

        sr.save_working = fail_sw
        old_summary = session["workers"][0]["summary"]
        try:
            session["workers"][0]["summary"] = "rolled-back-summary"
            with pytest.raises(RuntimeError, match="injected worker save failure"):
                app._publish(session_ids={sid})
        finally:
            sr.save_working = orig_sw
        assert app.db.execute(
            "SELECT generation FROM session_worker_meta WHERE session_id=?", (sid,)
        ).fetchone()[0] == gen_before
        assert load(app.db, wref)[0]["summary"] == old_summary

        # Embedded $resource in a worker falls back cleanly to inline storage and cleans SQLite rows.
        session["workers"][0]["summary"] = old_summary
        session["workers"][0]["attachment"] = {"$resource": "d" * 64, "bytes": 12}
        app._publish(session_ids={sid})
        assert MARKER not in app._session_projection_refs[sid] or "workers" not in app._session_projection_refs[sid].get(MARKER, {})
        assert app.db.execute("SELECT COUNT(*) FROM session_worker_meta WHERE session_id=?", (sid,)).fetchone()[0] == 0

        # Remove $resource -> re-externalizes cleanly into SQLite with incarnation == 2!
        session["workers"][0].pop("attachment")
        app._publish(session_ids={sid})
        wref2 = app._session_projection_refs[sid][MARKER]["workers"]
        assert wref2["workerProjection"] == 1 and wref2["incarnation"] == 2
    finally:
        await app.close()

    # Cold restart: verify workers reload cleanly and deletion purges SQLite rows!
    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        reopened = app2._session(sid, hydrate=False)
        assert isinstance(reopened, ColdRecord)
        reloaded = copy.deepcopy(reopened["workers"])
        assert len(reloaded) == 15

        app2._state["sessions"] = [s for s in app2._state["sessions"] if s["id"] != sid]
        save_working(app2.db, app2._state, {}, {sid})
        app2.db.commit()
        assert app2.db.execute("SELECT COUNT(*) FROM session_worker_meta WHERE session_id=?", (sid,)).fetchone()[0] == 0
        assert app2.db.execute("SELECT COUNT(*) FROM session_worker_rows WHERE session_id=?", (sid,)).fetchone()[0] == 0
        assert app2.db.execute(
            "SELECT next_incarnation FROM session_worker_incarnations WHERE session_id=?", (sid,)
        ).fetchone()[0] >= 3
    finally:
        await app2.close()
