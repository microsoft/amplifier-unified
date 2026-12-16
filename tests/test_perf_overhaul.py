"""Focused regression tests for Stage 0 instrumentation & Stage 1 performance fixes."""
from __future__ import annotations

import asyncio
import gc
import json
from pathlib import Path
from types import SimpleNamespace

from amplifier_web import resource_roots
from amplifier_web.coordination import TargetSignal
from amplifier_web.history_projection_process import cleanup_stale_spools
from amplifier_web.history_revision import _compact_settled_receipt
from amplifier_web.performance_diagnostics import PerformanceDiagnostics, TimedLock
from amplifier_web.service import AppService
from amplifier_web.storage_migration import close_maintenance
from test_service import Runtime


async def test_target_signal_scoping_wildcard_and_cleanup():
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

    # Wildcard waiter must wake even on targeted notifications
    wild_task = asyncio.create_task(signal.wait(read_wild, wait_ms=250, targets=None))
    target_task = asyncio.create_task(signal.wait(read_target, wait_ms=250, targets=("A",)))
    await asyncio.sleep(0.02)

    for _ in range(15):
        signal.notify({"B"})
        await asyncio.sleep(0.005)

    wild_res = await asyncio.wait_for(wild_task, 0.2)
    assert wild_res["changed"] is True
    assert target_reads == 1, f"Unrelated notifications woke target waiter ({target_reads} reads)"

    signal.notify({"A"})
    target_res = await asyncio.wait_for(target_task, 0.2)
    assert target_res["changed"] is True
    assert target_reads == 2
    assert signal._targets == {}, "Target wait slots must be released after exit"


async def test_client_views_bound_reads_and_project_do_not_mark_dirty(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        app.clients.attach("c-read-test")
        # Prime one-time attachmentDraftId then save clean baseline
        with app.clients.bind("c-read-test"):
            _ = app.clients.project(dict(app._state))
        app.clients.save()
        assert "c-read-test" not in app.clients.dirty

        with app.clients.bind("c-read-test"):
            _ = app.state["revision"]
            _ = app.state["sessions"]
            _ = app.state.get("selectedSessionId")
            _ = app.clients.project(dict(app._state))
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


def test_history_revision_compaction_preserves_superseded_and_small_receipts():
    huge = "x" * 300_000
    receipt = {
        "phase": "prepared",
        "messageId": "m1",
        "operationId": "op1",
        "contextBefore": [{"role": "user", "content": huge}],
        "nativeBefore": [{"role": "user", "content": huge}],
        "result": {"messages": []},
    }
    # Committed oversized receipt drops rollback payloads
    committed = json.loads(_compact_settled_receipt(receipt, "committed"))
    assert committed["phase"] == "committed"
    assert committed["rollbackCompacted"] is True
    assert "contextBefore" not in committed and "nativeBefore" not in committed

    # Superseded (uncertain recovery) receipt MUST retain rollback payloads
    superseded = json.loads(_compact_settled_receipt(receipt, "superseded"))
    assert superseded["phase"] == "superseded"
    assert "contextBefore" in superseded and "nativeBefore" in superseded

    # Small committed receipt remains intact
    small = {**receipt, "contextBefore": [{"role": "user", "content": "hi"}], "nativeBefore": []}
    small_committed = json.loads(_compact_settled_receipt(small, "committed"))
    assert "contextBefore" in small_committed


def test_cleanup_stale_spools_removes_only_old_spool_dirs(tmp_path: Path):
    import os
    import time

    old_spool = tmp_path / "projection-spool-old123"
    fresh_spool = tmp_path / "projection-spool-fresh456"
    unrelated = tmp_path / "other-dir"
    for d in (old_spool, fresh_spool, unrelated):
        d.mkdir()
    past = time.time() - 600
    os.utime(old_spool, (past, past))
    os.utime(unrelated, (past, past))

    removed = cleanup_stale_spools(tmp_path, max_age_seconds=300)
    assert removed == 1
    assert not old_spool.exists()
    assert fresh_spool.exists()
    assert unrelated.exists()
