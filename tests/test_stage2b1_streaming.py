"""Tests for Phase 2B.1: ephemeral streaming decouple, latest-only SubscriberSlot, and idempotent streaming_preview."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from amplifier_web import storage_migration, streaming_preview
from amplifier_web.server import create_app
from amplifier_web.service import AppService
from amplifier_web.session_projection import view_path
from amplifier_web.subscriber_slots import SubscriberSlot
from test_service import Runtime


async def _drain_storage_maintenance(app: AppService) -> None:
    """Wait for any startup/setup background resource-GC sweep before asserting zero SQLite writes."""
    task = getattr(app, "_storage_maintenance_task", None)
    if task is not None:
        await task


async def test_subscriber_slot_per_frame_kind_priority_multi_shell_and_no_cross_eviction():
    slot = SubscriberSlot()
    assert slot.empty() and not slot.full() and slot.qsize() == 0 and slot.maxsize == 1

    # Unbound queues preserve shell invalidations per shellClientId (never cross-evict).
    slot.put_nowait({"shellClientId": "client-1"})
    slot.put_nowait({"shellClientId": "client-2"})
    slot.put_nowait({"shellClientId": "client-1"})  # coalesces duplicate for client-1
    slot.put_nowait({"revision": 5, "sessions": []})
    for seq in range(50):
        slot.put_nowait({"revision": 5, "_ephemeralStream": True, "_streamSeq": seq, "text": f"chunk-{seq}"})

    assert slot.qsize() == 4
    assert slot.get_nowait() == {"shellClientId": "client-1"}
    assert slot.get_nowait() == {"shellClientId": "client-2"}

    # Putting a newer durable state supersedes any older ephemeral stream frame.
    slot.put_nowait({"revision": 6, "sessions": [{"id": "s1"}]})
    assert slot.qsize() == 1
    assert slot.get_nowait()["revision"] == 6
    assert slot.empty()

    # Pure stream frames coalesce latest-only and wake async consumers cleanly.
    waiter = asyncio.create_task(slot.get())
    await asyncio.sleep(0)
    slot.put_kind("stream", {"revision": 6, "_ephemeralStream": True, "_streamSeq": 1})
    slot.put_kind("stream", {"revision": 6, "_ephemeralStream": True, "_streamSeq": 2})
    got = await asyncio.wait_for(waiter, 1.0)
    assert got["_streamSeq"] == 2
    assert slot.empty()


async def test_stream_only_fast_path_works_for_bound_web_client_and_deleted_chat_tombstones(tmp_path: Path):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        # Attach a real bound web client AND create + tombstone a deleted chat.
        app.clients.attach("web-1", kind="web")
        with app.clients.bind("web-1"):
            await app.dispatch("session.create", {"title": "Deleted Tombstone Chat"})
            deleted_sid = app.state["selectedSessionId"]
            await app.dispatch("session.create", {"title": "Heavy Streaming Chat"})
            sid = app.state["selectedSessionId"]
        # Simulate a persisted tombstone in _deleted_session_ids (as loaded on startup).
        app._state["sessions"] = [s for s in app._state["sessions"] if s["id"] != deleted_sid]
        app._deleted_session_ids.add(deleted_sid)
        app._publish()
        assert deleted_sid in app._deleted_session_ids

        session = app._session(sid)
        session["messages"] = [
            {"id": f"m-{i}", "role": "assistant", "text": f"history-{i}-" + ("h" * 2048)}
            for i in range(400)
        ]
        app._publish(session_ids={sid})

        vp = view_path(app.data_dir, session)
        view_mtime_before = vp.stat().st_mtime_ns
        view_text_before = vp.read_text(encoding="utf-8")
        artifacts_dir = app.data_dir / "artifacts"
        artifacts_before = set(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else set()

        # Bound web client with a real Canvas document (whose body is replaced by
        # contentResource in client_views.saved) must ALSO take the zero-write fast path!
        with app.clients.bind("web-1"):
            await app.dispatch("canvas.show", {
                "title": "Design Notes",
                "kind": "markdown",
                "content": "# Live Canvas\n" + ("details " * 100),
            })
            _ = app.browser_state()
            queue = app.subscribe()
        # Let any startup/setup background resource-GC sweep settle before measuring
        # streaming SQLite writes; otherwise its asynchronous DELETE FROM state_resources
        # can land during the ephemeral-streaming assertion window on slower runners.
        await _drain_storage_maintenance(app)
        # Re-capture baseline after canvas.show committed.
        view_mtime_before = vp.stat().st_mtime_ns
        view_text_before = vp.read_text(encoding="utf-8")
        artifacts_before = set(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else set()

        # First chunk triggers prompt checkpoint (1 tiny streaming_preview + revision write; 0 view.json writes).
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Hello"})
        frame1 = await asyncio.wait_for(queue.get(), timeout=2.0)
        assert frame1["sessions"][0]["streaming"] == "Hello"
        rev_after_first = app.state["revision"]
        assert vp.stat().st_mtime_ns == view_mtime_before
        assert vp.read_text(encoding="utf-8") == view_text_before
        previews = streaming_preview.load_all(app.db)[sid]
        assert len(previews) == 1 and previews[0]["text"] == "Hello"
        assert previews[0]["streamId"] == session["streamingId"]

        # Subsequent ticks within the 2.0 s checkpoint interval do ZERO SQLite writes & ZERO view.json writes!
        changes_before = app.db.total_changes
        for idx in range(1, 6):
            await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": f" chunk-{idx}"})
            live = await asyncio.wait_for(queue.get(), timeout=2.0)
            assert live.get("_ephemeralStream") is True
            assert live.get("_streamSeq", 0) >= idx
            assert live["revision"] == rev_after_first
            assert live["sessions"][0]["streaming"].endswith(f" chunk-{idx}")

        assert app.db.total_changes == changes_before, "Bound web client + tombstone must still do 0 SQLite writes"
        assert vp.stat().st_mtime_ns == view_mtime_before
        artifacts_after = set(artifacts_dir.iterdir()) if artifacts_dir.is_dir() else set()
        assert artifacts_after <= artifacts_before, "Streaming must create 0 new artifact files"

        # Terminal assistant.message commits durably and deletes streaming_preview atomically!
        final_text = session["streaming"]
        stream_id = session["streamingId"]
        await app.on_runtime_event("assistant.message", {"sessionId": sid, "text": final_text})
        assert sid not in streaming_preview.load_all(app.db)
        assert app._session(sid)["messages"][-1]["streamId"] == stream_id
        app.unsubscribe(queue)
    finally:
        await app.close()


async def test_input_id_switch_durably_persists_settled_interrupted_message(tmp_path: Path):
    """Switching streamingInputId inside assistant.delta must NOT drop the settled message on crash."""
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Input Switch Crash"})
        sid = app.state["selectedSessionId"]
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "inputId": "in-A", "text": "First stream"})
        stream_a = app._session(sid)["streamingId"]
        await app._flush_pending_progress()

        # Input switches to in-B: settles in-A into session['messages'] and starts in-B.
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "inputId": "in-B", "text": "Second stream"})
        stream_b = app._session(sid)["streamingId"]
        assert stream_a != stream_b
        assert app._progress_stream_only is False, "Input switch settling a stream must take durable path"
        await app._flush_pending_progress()

        # Abrupt crash (close DB + publishing lock without graceful AppService.close()).
        await storage_migration.close_maintenance(app)
        app.db.close()
        await app.publishing.close()
    finally:
        for task in list(app.tasks):
            task.cancel()
        await asyncio.gather(*app.tasks, return_exceptions=True)

    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        msgs = app2._session(sid)["messages"]
        by_stream = {m.get("streamId"): m for m in msgs if m.get("streamId")}
        assert stream_a in by_stream and stream_b in by_stream
        assert by_stream[stream_a]["text"] == "[Interrupted response]\n\nFirst stream"
        assert by_stream[stream_a]["inputId"] == "in-A"
        assert by_stream[stream_b]["text"] == "[Interrupted response]\n\nSecond stream"
        assert by_stream[stream_b]["inputId"] == "in-B"
    finally:
        await app2.close()


async def test_external_save_changes_during_pending_stream_never_spins_event_loop(tmp_path: Path):
    """If _save_changes() checkpoints an active stream externally, _flush_progress must retire cleanly."""
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "No Spin Chat"})
        sid = app.state["selectedSessionId"]
        app.stream_buffers.checkpoint_interval = 0.05
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "chunk-1"})
        # Simulate capacity.py / model_admission.py calling _save_changes(sessions={sid}) while pending.
        app._save_changes(sessions={sid})
        assert not app.stream_buffers.is_dirty(sid)
        assert app._progress_dirty is True

        # Wait past the 0.25 s unobserved progress timer + checkpoint_interval;
        # loop must stay responsive and clear _progress_dirty without spinning!
        await asyncio.wait_for(asyncio.sleep(0.35), timeout=1.0)
        assert app._progress_dirty is False
        assert app._progress_publish_task is None
    finally:
        await app.close()


async def test_streaming_preview_crash_recovery_genuine_stale_ignore_and_error_propagation(tmp_path: Path):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Crash Recovery Chat"})
        sid = app.state["selectedSessionId"]
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Partial before hard crash"})
        await app._flush_pending_progress()
        stream_id = app._session(sid)["streamingId"]
        assert streaming_preview.load_all(app.db)[sid][0]["text"] == "Partial before hard crash"
        await storage_migration.close_maintenance(app)
        app.db.close()
        await app.publishing.close()
    finally:
        for task in list(app.tasks):
            task.cancel()
        await asyncio.gather(*app.tasks, return_exceptions=True)

    # Restart #1: preview settles cleanly into one [Interrupted response] message with exact streamId.
    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        settled = app2._session(sid)
        assert "streaming" not in settled and "streamingId" not in settled
        last = settled["messages"][-1]
        assert last["text"] == "[Interrupted response]\n\nPartial before hard crash"
        assert last["streamId"] == stream_id and last["partial"] is True
    finally:
        await app2.close()

    # Inject a stale preview AFTER graceful close via a separate sqlite3 connection so it
    # genuinely exists on disk when app3 starts (proving _already_recorded() actually runs!).
    conn = sqlite3.connect(state_dir / "app.sqlite3")
    try:
        streaming_preview.upsert_preview(conn, sid, stream_id, "Stale ghost text")
        conn.commit()
        assert sid in streaming_preview.load_all(conn)
    finally:
        conn.close()

    app3 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        msgs = app3._session(sid)["messages"]
        assert sum(m.get("streamId") == stream_id for m in msgs) == 1
        assert all("Stale ghost text" not in m.get("text", "") for m in msgs)
        # Startup's own _save_full already purged the stale preview without needing another _publish()!
        assert sid not in streaming_preview.load_all(app3.db)

        # Non-missing-table SQLite errors MUST propagate instead of pretending table is empty.
        await storage_migration.close_maintenance(app3)
        app3.db.close()
        with pytest.raises(sqlite3.ProgrammingError):
            streaming_preview.has_any_rows(app3.db)
    finally:
        await app3.publishing.close()
        for task in list(app3.tasks):
            task.cancel()
        await asyncio.gather(*app3.tasks, return_exceptions=True)


async def test_sse_browser_and_wire_v1_session_stream_contracts(tmp_path: Path, authenticated_client):
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), voice=False,
        background_updates=False, preload_providers=False,
    )
    service = app["service"]
    await service.history.close()
    await service.diagnostics.close()
    client = await authenticated_client(app)
    await client.post("/api/clients/attach", json={"clientId": "sse-client", "kind": "web"})
    headers = {"X-Amplifier-Client": "sse-client"}
    await service.dispatch("session.create", {"title": "SSE Stream Chat"})
    sid = service.state["selectedSessionId"]
    with service.clients.bind("sse-client"):
        service.clients.records["sse-client"]["selectedSessionId"] = sid
        service.clients.dirty.add("sse-client")
        service._publish()

    async def read_sse_frame(resp):
        event = identity = data = None
        while True:
            line = (await asyncio.wait_for(resp.content.readline(), 3.0)).decode("utf-8")
            if line == "\n":
                if event is not None:
                    return event, identity, json.loads(data)
                continue
            if line.startswith("event: "):
                event = line[7:].strip()
            elif line.startswith("id: "):
                identity = line[4:].strip()
            elif line.startswith("data: "):
                data = line[6:].strip()

    async def read_until(resp, pred):
        for _ in range(10):
            ev, ident, payload = await read_sse_frame(resp)
            if pred(payload):
                return ev, ident, payload
        raise AssertionError("Expected SSE frame not observed")

    async with client.get("/api/events", headers=headers) as b_resp, \
               client.get(f"/api/sessions/{sid}/events", headers=headers) as s_resp:
        assert b_resp.status == 200 and s_resp.status == 200
        _, b_id0, b_p0 = await read_sse_frame(b_resp)
        _, s_id0, s_p0 = await read_sse_frame(s_resp)
        assert "_ephemeralStream" not in b_p0 and "_streamSeq" not in b_p0
        assert s_id0 == f"{service.instance_id}:{s_p0['revision']}"

        # Drain startup/setup resource GC before Chunk 1 so a slow sweep neither
        # burns into the 2.0 s checkpoint interval nor writes during Chunk 2.
        await _drain_storage_maintenance(service)

        # Chunk 1 checkpoints (durable revision + 1).
        await service.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Part 1"})
        _, b_id1, b_p1 = await read_until(b_resp, lambda p: (p.get("sessions") or [{}])[0].get("streaming") == "Part 1")
        _, s_id1, s_p1 = await read_until(s_resp, lambda p: (p.get("session") or {}).get("streaming") == "Part 1")
        assert b_id1 != b_id0 and b_p1["sessions"][0]["streaming"] == "Part 1"
        assert s_id1 == f"{service.instance_id}:{s_p1['revision']}"

        # Chunk 2 (within 2.0 s) does 0 SQLite writes: browser SSE advances to <rev>:s<seq>,
        # while Wire v1 session SSE preserves documented <instance>:<rev> format and delivers updated text!
        changes_before = service.db.total_changes
        await service.on_runtime_event("assistant.delta", {"sessionId": sid, "text": " + Part 2"})
        _, b_id2, b_p2 = await read_until(b_resp, lambda p: (p.get("sessions") or [{}])[0].get("streaming") == "Part 1 + Part 2")
        _, s_id2, s_p2 = await read_until(s_resp, lambda p: (p.get("session") or {}).get("streaming") == "Part 1 + Part 2")
        assert b_id2.startswith(f"{b_p1['revision']}:s") and b_id2 != b_id1
        assert b_p2["revision"] == b_p1["revision"]
        assert b_p2["sessions"][0]["streaming"] == "Part 1 + Part 2"
        assert s_id2 == f"{service.instance_id}:{s_p2['revision']}"
        assert s_p2["session"]["streaming"] == "Part 1 + Part 2"
        assert "_ephemeralStream" not in b_p2 and "_streamSeq" not in b_p2
        assert service.db.total_changes == changes_before
