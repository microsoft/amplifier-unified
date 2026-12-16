"""Focused regression tests for Stage 0 instrumentation & Stage 1 performance fixes."""
from __future__ import annotations

import asyncio
import gc
import json
import os
from pathlib import Path
from types import SimpleNamespace

from amplifier_web import resource_roots
from amplifier_web.coordination import TargetSignal
from amplifier_web.history_projection_process import cleanup_stale_spools
from amplifier_web.performance_diagnostics import PerformanceDiagnostics, TimedLock
from amplifier_web.service import AppService
from amplifier_web.session_projection import persist, view_path
from amplifier_web.storage_migration import close_maintenance
from test_service import Runtime


async def test_target_signal_scoping_wildcard_global_event_and_cleanup():
    signal = TargetSignal()
    target_reads = 0
    wild_reads = 0

    def read_target():
        nonlocal target_reads
        target_reads += 1
        return {"changed": target_reads >= 2}

    def read_wild():
        nonlocal wild_reads
        wild_reads += 1
        return {"changed": wild_reads >= 2}

    # Global signal.event (used by capacity_wait) must rotate on targeted notify too.
    global_before = signal.event
    wild_task = asyncio.create_task(signal.wait(read_wild, wait_ms=250, targets=None))
    target_task = asyncio.create_task(signal.wait(read_target, wait_ms=250, targets=("A",)))
    await asyncio.sleep(0.02)

    for _ in range(15):
        signal.notify({"B"})
        await asyncio.sleep(0.005)

    assert global_before.is_set(), "signal.event must rotate on targeted notify for capacity waiters"
    wild_res = await asyncio.wait_for(wild_task, 0.2)
    assert wild_res["changed"] is True
    assert target_reads == 1, f"Unrelated notifications woke target waiter ({target_reads} reads)"

    signal.notify({"A"})
    target_res = await asyncio.wait_for(target_task, 0.2)
    assert target_res["changed"] is True
    assert target_reads == 2
    assert signal._targets == {}, "Target wait slots must be released after exit"
    assert signal._global_waiters == set(), "Global waiter slots must be released after exit"


async def test_client_views_browser_state_does_not_mark_dirty(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        app.clients.attach("c-read-test")
        # Prime one-time attachmentDraftId then save clean baseline
        with app.clients.bind("c-read-test"):
            _ = app.browser_state()
        app.clients.save()
        assert "c-read-test" not in app.clients.dirty

        with app.clients.bind("c-read-test"):
            _ = app.state["revision"]
            _ = app.state["sessions"]
            _ = app.state.get("selectedSessionId")
            _ = app.browser_state()
        assert "c-read-test" not in app.clients.dirty

        with app.clients.bind("c-read-test"):
            app.state["selectedWorkspaceId"] = "ws-new"
        assert "c-read-test" in app.clients.dirty
    finally:
        await close_maintenance(app)
        app.db.close()


async def test_resource_roots_ignores_scalar_revision_bumps(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        snap1 = resource_roots.capture(app.db)
        app.db.execute(
            "INSERT OR REPLACE INTO state_records VALUES ('revision', '', ?)",
            (json.dumps(99999),),
        )
        app.db.commit()
        snap2 = resource_roots.capture(app.db)
        assert snap1 == snap2
    finally:
        await close_maintenance(app)
        app.db.close()


async def test_per_session_progress_deadlines_isolate_background_from_observed(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Viewed"})
        viewed = app.state["selectedSessionId"]
        await app.dispatch("session.create", {"title": "Background"})
        background = app.state["selectedSessionId"]
        app.clients.attach("viewer-1")
        app.clients.records["viewer-1"]["selectedSessionId"] = viewed
        with app.clients.bind("viewer-1"):
            queue = app.subscribe()
        while not queue.empty():
            queue.get_nowait()

        await app.on_runtime_event("assistant.delta", {"sessionId": background, "text": "bg"})
        await app.on_runtime_event("assistant.delta", {"sessionId": viewed, "text": "obs"})

        # Observed session reaches subscriber at 50ms while background remains pending
        snap = await asyncio.wait_for(queue.get(), 0.16)
        assert "obs" in str(snap)
        assert background in app._progress_due_by_session
        assert viewed not in app._progress_due_by_session

        # Background session flushes cleanly on its own 250ms deadline
        await asyncio.wait_for(asyncio.shield(app._progress_publish_task), 0.35)
        assert not app._progress_dirty
        app.unsubscribe(queue)
    finally:
        await close_maintenance(app)
        app.db.close()


async def test_failed_scoped_save_not_dropped_by_subsequent_progress_deadline(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Session A"})
        sid_a = app.state["selectedSessionId"]
        await app.dispatch("session.create", {"title": "Session B"})
        sid_b = app.state["selectedSessionId"]

        # Simulate a failed scoped publish for A (leaves A in _progress_session_ids
        # without an entry in _progress_due_by_session).
        orig_save = app._save
        fail_once = {"flag": True}

        def flaky_save():
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("injected save failure")
            return orig_save()

        app._save = flaky_save
        app._session(sid_a)["streaming"] = "saved-after-retry"
        try:
            app._publish(session_ids={sid_a})
        except RuntimeError:
            pass
        assert app._progress_dirty is True
        assert sid_a in app._progress_session_ids

        # Now B schedules a progress deadline; committing due progress must NOT drop A.
        app._session(sid_b)["streaming"] = "b-progress"
        app._progress_session_ids.add(sid_b)
        app._progress_due_by_session[sid_b] = asyncio.get_running_loop().time() - 1.0
        app._commit_due_progress()

        assert not app._progress_dirty
        view_a = json.loads(view_path(app.data_dir, app._session(sid_a)).read_text(encoding="utf-8"))
        assert view_a.get("streaming") == "saved-after-retry"
    finally:
        await close_maintenance(app)
        app.db.close()


async def test_performance_diagnostics_stage0_and_gc_callback_never_deadlocks():
    diag = PerformanceDiagnostics()
    diag.start()
    try:
        service = SimpleNamespace(performance_diagnostics=diag)
        lock = TimedLock(service, "lock.wait")
        async with lock:
            await asyncio.sleep(0.01)
        with diag.measure("sync.op", synchronous=True):
            _ = sum(range(1000))
        diag.record_bytes("save.view_json.bytes", 4096)
        diag.record_lag(0.015)
        diag.record_lag(0.15)

        # Trigger gen-2 GC while holding diag.lock — must never deadlock!
        with diag.lock:
            gc.collect(2)

        snap = diag.snapshot()
        assert snap["lockHold"]["count"] == 1 and snap["lockHold"]["totalMs"] >= 5.0
        assert snap["operations"]["sync.op"]["threadCpuTotalMs"] >= 0.0
        assert snap["byteCounters"]["save.view_json.bytes"] == 4096
        assert snap["eventLoopHistogram"]["samples"] >= 2
        assert snap["gcPauses"]["count"] >= 1
    finally:
        await diag.close()


def test_cleanup_stale_spools_respects_live_owner_pid(tmp_path: Path):
    live_dir = tmp_path / "projection-spool-live"
    live_dir.mkdir()
    (live_dir / "owner.pid").write_text(str(os.getpid()), encoding="utf-8")
    os.utime(live_dir, (1_000_000, 1_000_000))

    dead_dir = tmp_path / "projection-spool-dead"
    dead_dir.mkdir()
    (dead_dir / "owner.pid").write_text("99999999", encoding="utf-8")

    legacy_fresh = tmp_path / "projection-spool-legacy-fresh"
    legacy_fresh.mkdir()

    removed = cleanup_stale_spools(tmp_path)
    assert live_dir.exists(), "Live host's spool must never be removed"
    assert legacy_fresh.exists(), "Recent legacy spool without owner.pid must be retained"
    if os.name != "nt":
        assert not dead_dir.exists(), "Dead PID spool should be cleaned up"
        assert removed == 1


def test_session_projection_rollback_verifies_on_disk_witness(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        sid = app.state["sessions"][0]["id"] if app.state["sessions"] else None
        if sid is None:
            session = {"id": "s-witness", "workspace": str(tmp_path), "title": "v1"}
            app._state["sessions"].append(session)
        else:
            session = app._session(sid)
        cache: dict[str, str] = {}
        by_id = {session["id"]: session}
        persist(app.data_dir, app._state, cache, session_ids={session["id"]}, by_id=by_id, db=app.db)
        p = view_path(app.data_dir, session)
        assert str(p) in cache

        # Externally overwrite view.json on disk; rollback undo must capture the
        # actual on-disk content rather than the stale cache string.
        external = '{"external":"truth"}'
        p.write_text(external, encoding="utf-8")
        session["title"] = "v2"
        undo: list[tuple[Path, str | None]] = []
        persist(app.data_dir, app._state, cache, session_ids={session["id"]}, by_id=by_id, undo=undo, db=app.db)
        assert undo and undo[0][1] == external

        # Two separate caches targeting the same path must never cross-validate.
        other_cache: dict[str, str] = {}
        session["title"] = "v3-other"
        persist(app.data_dir, app._state, other_cache, session_ids={session["id"]}, by_id=by_id, db=app.db)
        disk_text = p.read_text(encoding="utf-8")
        session["title"] = "v4-first"
        undo2: list[tuple[Path, str | None]] = []
        persist(app.data_dir, app._state, cache, session_ids={session["id"]}, by_id=by_id, undo=undo2, db=app.db)
        assert undo2 and undo2[0][1] == disk_text
    finally:
        app.db.close()
