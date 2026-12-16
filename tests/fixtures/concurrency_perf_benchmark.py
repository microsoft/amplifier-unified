"""Multi-session concurrency & large-history benchmark for amplifier-unified.

Measures the real scaling bottlenecks before and after refactoring:
1. Concurrent active sessions (1 vs 10 vs 20) streaming tokens & tool receipts
   with connected browser subscribers.
2. Coordination wait wake-up storm when unrelated sessions publish.
3. Recall FTS5 point read & replace latency.

Run directly:
    .venv/bin/python tests/fixtures/concurrency_perf_benchmark.py
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
import sys
import tempfile
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]


def proc_io() -> dict[str, int]:
    path = Path("/proc/self/io")
    if not path.exists():
        return {}
    out: dict[str, int] = {}
    for line in path.read_text().splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            out[key.strip()] = int(value.strip())
    return out


def io_delta(before: dict[str, int], after: dict[str, int]) -> dict[str, float | int]:
    if not before or not after:
        return {}
    return {
        "rchar_mb": round((after.get("rchar", 0) - before.get("rchar", 0)) / 1048576, 2),
        "wchar_mb": round((after.get("wchar", 0) - before.get("wchar", 0)) / 1048576, 2),
        "write_mb": round((after.get("write_bytes", 0) - before.get("write_bytes", 0)) / 1048576, 2),
        "cancelled_write_mb": round(
            (after.get("cancelled_write_bytes", 0) - before.get("cancelled_write_bytes", 0)) / 1048576,
            2,
        ),
        "syscr": after.get("syscr", 0) - before.get("syscr", 0),
        "syscw": after.get("syscw", 0) - before.get("syscw", 0),
    }


def _seed_session(app, idx: int, *, nodes_n: int = 2000, receipts_n: int = 2000, workers_n: int = 100):
    row = app._new_session({"title": f"Concurrent session {idx}"})
    sid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"bench-session-{idx}"))
    row["id"] = sid
    row["status"] = "working"
    row["messages"] = [
        {
            "id": f"msg-{i}",
            "role": "user" if i % 2 == 0 else "assistant",
            "text": f"Conversation message {i} " + ("content " * 20),
            "inputId": f"inp-{i}",
            "createdAt": 1700000000 + i,
        }
        for i in range(40)
    ]
    row["workers"] = [
        {
            "id": f"worker-{i}",
            "sessionId": f"child-{idx}-{i}",
            "status": "completed",
            "task": "Delegated subtask " * 16,
            "report": "Worker output " * 32,
            "reportReceipts": [{"id": f"r-{i}-{j}", "text": "Receipt text " * 32} for j in range(4)],
        }
        for i in range(workers_n)
    ]
    receipts = [
        {
            "id": f"llm-{idx}-{i}",
            "kind": "llm",
            "revision": 1,
            "producerId": "native",
            "turnId": f"turn-{i // 50}",
            "sessionId": sid,
            "rootSessionId": sid,
            "phase": "completed",
            "provider": "synthetic",
            "model": "none",
            "startedAt": 1700000000 + i,
            "endedAt": 1700000001 + i,
            "usage": {
                "inputTokens": 1000,
                "outputTokens": 100,
                "totalTokens": 1100,
                "costUsd": 0.01,
            },
        }
        for i in range(receipts_n)
    ]
    nodes = [dict(r, liveObservation=True) for r in receipts[-min(500, receipts_n) :]] + [
        {
            "id": f"tool-{idx}-{i}",
            "kind": "tool",
            "phase": "completed",
            "turnId": "turn-current",
            "sessionId": sid,
            "rootSessionId": sid,
            "tool": "read_file",
            "toolCallId": f"call-{idx}-{i}",
            "liveObservation": True,
            "revision": 1,
            "startedAt": 1700000000 + i,
            "endedAt": 1700000001 + i,
        }
        for i in range(nodes_n)
    ]
    row["execution"] = {
        "currentTurnId": "turn-current",
        "turns": [
            {
                "id": "turn-current",
                "inputId": "inp-0",
                "anchorMessageId": "msg-0",
                "phase": "running",
                "startedAt": 1700000000,
            }
        ]
        + [{"id": f"turn-{i}", "phase": "completed"} for i in range(max(1, receipts_n // 50))],
        "nodes": nodes,
        "retiredUsageNodes": receipts,
    }
    app._state["sessions"].append(row)
    return row


def _seed_stale_client_views(app, count: int) -> float:
    from amplifier_web.client_views import ClientViews

    fake_view = json.dumps(
        {
            "view": {"mode": "chat", "draft": "", "chatCanvas": {f"s-{j}": {"open": False} for j in range(100)}},
            "canvasTabs": {f"art-{j}": {"tabOpen": False, "lastViewedAt": j} for j in range(150)},
            "deviceCommands": [{"id": f"cmd-{j}", "payload": "x" * 1024} for j in range(10)],
        }
    )
    for i in range(count):
        app.db.execute("INSERT OR REPLACE INTO client_views VALUES (?, ?)", (f"stale-client-{i:04d}", fake_view))
    app.db.commit()
    t0 = time.perf_counter()
    app.clients = ClientViews(app)
    return (time.perf_counter() - t0) * 1000


def _attach_subscribers(app, sessions: list[dict], subscriber_count: int) -> list[tuple[str, asyncio.Queue]]:
    subs: list[tuple[str, asyncio.Queue]] = []
    for c in range(subscriber_count):
        cid = f"live-client-{c}"
        target_sid = sessions[c % len(sessions)]["id"]
        app.clients.attach(cid)
        app.clients.records[cid]["selectedSessionId"] = target_sid
        q: asyncio.Queue = asyncio.Queue(maxsize=4)
        app.queues.add(q)
        app.queue_clients[q] = cid
        subs.append((cid, q))
    return subs


async def _drive_ticks(app, sessions: list[dict], subs: list[tuple[str, asyncio.Queue]], ticks: int) -> int:
    emitted = 0
    for tick in range(ticks):
        for s_idx, session in enumerate(sessions):
            sid = session["id"]
            if tick % 4 == 3:
                ev = {
                    "id": f"live-tool-{s_idx}-{tick}",
                    "kind": "tool",
                    "phase": "completed",
                    "turnId": "turn-current",
                    "sessionId": sid,
                    "rootSessionId": sid,
                    "tool": "read_file",
                    "toolCallId": f"live-call-{s_idx}-{tick}",
                    "liveObservation": True,
                    "revision": 1,
                    "startedAt": 1700010000 + tick,
                    "endedAt": 1700010001 + tick,
                }
                await app.on_runtime_event("execution.event", ev)
            else:
                await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": f" token_{tick}"})
            emitted += 1
        for _, q in subs:
            while not q.empty():
                q.get_nowait()
        await asyncio.sleep(0.015)
    await app._flush_pending_progress()
    return emitted


async def bench_concurrent_streaming(
    session_count: int,
    subscriber_count: int,
    *,
    ticks: int = 12,
    nodes_n: int = 2000,
    receipts_n: int = 2000,
    workers_n: int = 100,
    client_views_n: int = 200,
) -> dict:
    from amplifier_web import resource_roots
    from amplifier_web.service import AppService
    from amplifier_web.storage_migration import close_maintenance
    from test_service import Runtime

    with tempfile.TemporaryDirectory(prefix="amp-bench-") as tmp:
        root = Path(tmp)
        app = AppService(root / "state", workspace=root, runtime=Runtime())
        subs: list[tuple[str, asyncio.Queue]] = []
        try:
            cv_load_ms = _seed_stale_client_views(app, client_views_n)
            sessions = [
                _seed_session(app, i, nodes_n=nodes_n, receipts_n=receipts_n, workers_n=workers_n)
                for i in range(session_count)
            ]
            app._publish_changes(sessions={s["id"] for s in sessions})
            subs = _attach_subscribers(app, sessions, subscriber_count)
            app._publish(session_ids=set(), record_only=True)

            dirty_before = len(app.clients.dirty)
            for cid, _ in subs:
                with app.clients.bind(cid):
                    _ = app.state["sessions"]
                    _ = app.clients.project(dict(app._state))
            dirty_after_read = len(app.clients.dirty)

            lags_ms: list[float] = []
            stop_lag = False

            async def lag_probe():
                while not stop_lag:
                    t0 = time.monotonic()
                    await asyncio.sleep(0.02)
                    lags_ms.append(max(0.0, (time.monotonic() - t0 - 0.02) * 1000))

            lag_task = asyncio.create_task(lag_probe())
            gc.collect()
            rev_before = app.state["revision"]
            io0 = proc_io()
            t_wall0 = time.perf_counter()
            t_cpu0 = time.thread_time()

            events_emitted = await _drive_ticks(app, sessions, subs, ticks)

            t_cpu1 = time.thread_time()
            t_wall1 = time.perf_counter()
            io1 = proc_io()
            stop_lag = True
            await lag_task

            t_gc0 = time.perf_counter()
            snap = resource_roots.capture(app.db)
            gc_capture_ms = (time.perf_counter() - t_gc0) * 1000
            snap_bytes = sum(len(r[2]) for r in (snap.records or ())) + sum(
                sum(len(v) for _, v in rows) for _, rows in snap.stores
            )

            art_dir = root / "state" / "artifacts"
            art_files = list(art_dir.iterdir()) if art_dir.exists() else []
            art_mb = sum(f.stat().st_size for f in art_files if f.is_file()) / 1048576

            lags_sorted = sorted(lags_ms)
            p95_lag = lags_sorted[int(len(lags_sorted) * 0.95)] if lags_sorted else 0.0
            max_lag = lags_sorted[-1] if lags_sorted else 0.0
            wall_ms = (t_wall1 - t_wall0) * 1000
            cpu_ms = (t_cpu1 - t_cpu0) * 1000

            return {
                "sessions": session_count,
                "subscribers": subscriber_count,
                "events": events_emitted,
                "revisions_bumped": app.state["revision"] - rev_before,
                "wall_ms": round(wall_ms, 1),
                "cpu_ms": round(cpu_ms, 1),
                "cpu_ms_per_event": round(cpu_ms / max(1, events_emitted), 2),
                "events_per_sec": round(events_emitted / max(0.001, wall_ms / 1000), 1),
                "p95_lag_ms": round(p95_lag, 1),
                "max_lag_ms": round(max_lag, 1),
                "io": io_delta(io0, io1),
                "artifacts_count": len(art_files),
                "artifacts_mb": round(art_mb, 2),
                "client_views_load_ms": round(cv_load_ms, 1),
                "client_views_dirty_after_read": dirty_after_read - dirty_before,
                "gc_capture_ms": round(gc_capture_ms, 1),
                "gc_capture_mb": round(snap_bytes / 1048576, 2),
            }
        finally:
            for _, q in subs:
                app.queues.discard(q)
                app.queue_clients.pop(q, None)
            await close_maintenance(app)
            app.db.close()


def bench_recall(n_sources: int = 500, msgs_per_source: int = 40) -> dict:
    from amplifier_recall.store import RecallStore

    with tempfile.TemporaryDirectory(prefix="amp-recall-bench-") as tmp:
        db_path = Path(tmp) / "recall.sqlite3"
        store = RecallStore(db_path)
        t_seed0 = time.perf_counter()
        for s in range(n_sources):
            sid = f"sess-{s:05d}"
            rows = [
                {
                    "id": f"m-{m}",
                    "role": "assistant" if m % 2 else "user",
                    "text": f"Session {s} message {m} discussing amplifier performance latency sqlite indexing " * 4,
                }
                for m in range(msgs_per_source)
            ]
            store.replace({"id": sid, "title": f"Session {s}"}, f"sig-{s}", 1, rows)
        seed_ms = (time.perf_counter() - t_seed0) * 1000

        t_read0 = time.perf_counter()
        for i in range(10):
            sid = f"sess-{i * 40:05d}"
            msg = store.message(sid, "m-20")
            assert msg is not None
        read_10_ms = (time.perf_counter() - t_read0) * 1000

        t_rep0 = time.perf_counter()
        for i in range(10):
            sid = f"sess-{i * 40:05d}"
            store.replace(
                {"id": sid, "title": f"Session {i}"},
                f"sig-new-{i}",
                2,
                [{"id": "m-0", "role": "user", "text": "Updated message content"}],
            )
        replace_10_ms = (time.perf_counter() - t_rep0) * 1000
        db_mb = db_path.stat().st_size / 1048576
        store.close()
        return {
            "sources": n_sources,
            "total_messages": n_sources * msgs_per_source,
            "db_mb": round(db_mb, 2),
            "seed_ms": round(seed_ms, 1),
            "read_10_ms": round(read_10_ms, 1),
            "replace_10_ms": round(replace_10_ms, 1),
        }


async def bench_coordination_wakeups(waiter_count: int = 10, publishes: int = 20) -> dict:
    from amplifier_web.service import AppService
    from amplifier_web.storage_migration import close_maintenance
    from test_service import Runtime

    with tempfile.TemporaryDirectory(prefix="amp-coord-bench-") as tmp:
        root = Path(tmp)
        app = AppService(root / "state", workspace=root, runtime=Runtime())
        try:
            target = _seed_session(app, 0, nodes_n=100, receipts_n=100, workers_n=10)
            target["messages"] = [
                {"id": f"a-{i}", "role": "assistant", "text": f"Result {i} " * 20, "createdAt": 1700000000 + i}
                for i in range(200)
            ]
            other = _seed_session(app, 1, nodes_n=50, receipts_n=50, workers_n=5)
            app._publish_changes(sessions={target["id"], other["id"]})

            cursor = None
            while True:
                page = await app.coordination.wait(
                    {"targets": [{"sessionId": target["id"], **({"afterCursor": cursor} if cursor else {})}], "waitMs": 0}
                )
                entry = page["targets"][0]
                cursor = entry["nextCursor"]
                if not entry.get("hasMore"):
                    break

            orig_snap = app.coordination.snapshot
            snap_calls = 0

            def counting_snap(*args, **kwargs):
                nonlocal snap_calls
                snap_calls += 1
                return orig_snap(*args, **kwargs)

            app.coordination.snapshot = counting_snap

            wait_tasks = [
                asyncio.create_task(
                    app.coordination.wait(
                        {"targets": [{"sessionId": target["id"], "afterCursor": cursor}], "waitMs": 350}
                    )
                )
                for _ in range(waiter_count)
            ]
            await asyncio.sleep(0.02)
            t0 = time.perf_counter()
            for p in range(publishes):
                other["streaming"] = f"unrelated delta {p}"
                app._publish_changes(sessions={other["id"]}, detail_only=True)
                await asyncio.sleep(0.01)
            await asyncio.gather(*wait_tasks, return_exceptions=True)
            elapsed_ms = (time.perf_counter() - t0) * 1000
            return {
                "waiters": waiter_count,
                "unrelated_publishes": publishes,
                "snapshot_rebuilds": snap_calls,
                "elapsed_ms": round(elapsed_ms, 1),
            }
        finally:
            await close_maintenance(app)
            app.db.close()


async def main():
    results: dict = {}
    print("=== 1. Concurrent Streaming & Tool Events (1, 10, 20 sessions) ===", flush=True)
    results["streaming"] = []
    for n_sess, n_sub in [(1, 1), (10, 4), (20, 8)]:
        row = await bench_concurrent_streaming(n_sess, n_sub, ticks=12)
        results["streaming"].append(row)
        print(json.dumps(row), flush=True)

    print("\n=== 2. Coordination Wake-up Storm (10 waiters, 20 unrelated publishes) ===", flush=True)
    results["coordination"] = await bench_coordination_wakeups(10, 20)
    print(json.dumps(results["coordination"]), flush=True)

    print("\n=== 3. Recall FTS5 Point Read & Replace (500 sources x 40 msgs = 20k rows) ===", flush=True)
    results["recall"] = bench_recall(500, 40)
    print(json.dumps(results["recall"]), flush=True)

    out_path = os.environ.get("BENCH_OUT")
    if out_path:
        Path(out_path).write_text(json.dumps(results, indent=2) + "\n")


if __name__ == "__main__":
    asyncio.run(main())
