"""Tests for Phase 2B.1: ephemeral streaming decouple, latest-only SubscriberSlot, and idempotent streaming_preview."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from amplifier_web import streaming_preview
from amplifier_web.server import create_app
from amplifier_web.service import AppService
from amplifier_web.session_projection import view_path
from amplifier_web.subscriber_slots import SubscriberSlot
from test_service import Runtime


async def test_subscriber_slot_per_frame_kind_priority_and_no_cross_eviction():
    slot = SubscriberSlot()
    assert slot.empty() and not slot.full() and slot.qsize() == 0

    # A burst of ephemeral stream frames never evicts a pending shell or state frame.
    slot.put_nowait({"shellClientId": "client-1"})
    slot.put_nowait({"revision": 5, "sessions": []})
    for seq in range(50):
        slot.put_nowait({"revision": 5, "_ephemeralStream": True, "_streamSeq": seq, "text": f"chunk-{seq}"})

    assert slot.qsize() == 3
    first = slot.get_nowait()
    assert first == {"shellClientId": "client-1"}

    # Putting a newer durable state supersedes any older ephemeral stream frame.
    slot.put_nowait({"revision": 6, "sessions": [{"id": "s1"}]})
    assert slot.qsize() == 1
    second = slot.get_nowait()
    assert second["revision"] == 6
    assert slot.empty()

    # Pure stream frames coalesce latest-only and wake async consumers cleanly.
    waiter = asyncio.create_task(slot.get())
    await asyncio.sleep(0)
    slot.put_kind("stream", {"revision": 6, "_ephemeralStream": True, "_streamSeq": 1})
    slot.put_kind("stream", {"revision": 6, "_ephemeralStream": True, "_streamSeq": 2})
    got = await asyncio.wait_for(waiter, 1.0)
    assert got["_streamSeq"] == 2
    assert slot.empty()


async def test_stream_only_fast_path_skips_view_json_and_zero_writes_between_checkpoints(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Heavy Streaming Chat"})
        sid = app.state["selectedSessionId"]
        session = app._session(sid)
        # Seed ~1 MB of historical messages so any accidental view.json / blob rewrite is obvious.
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
        queue = app.subscribe()

        # First chunk triggers prompt checkpoint (1 tiny streaming_preview + revision write; 0 view.json writes).
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Hello"})
        await asyncio.sleep(0.12)
        frame1 = queue.get_nowait()
        assert frame1["sessions"][0]["streaming"] == "Hello"
        rev_after_first = app.state["revision"]
        assert vp.stat().st_mtime_ns == view_mtime_before
        assert vp.read_text(encoding="utf-8") == view_text_before
        assert "streaming" not in json.loads(view_text_before)
        preview = streaming_preview.load_all(app.db)[sid]
        assert preview["text"] == "Hello" and preview["streamId"] == session["streamingId"]

        # Subsequent ticks within the 2.0 s checkpoint interval do ZERO SQLite writes & ZERO view.json writes!
        changes_before = app.db.total_changes
        for idx in range(1, 6):
            await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": f" chunk-{idx}"})
            await asyncio.sleep(0.08)
            live = queue.get_nowait()
            assert live.get("_ephemeralStream") is True
            assert live.get("_streamSeq", 0) >= idx
            assert live["revision"] == rev_after_first
            assert live["sessions"][0]["streaming"].endswith(f" chunk-{idx}")

        assert app.db.total_changes == changes_before, "Intermediate live stream ticks must do 0 SQLite writes"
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


async def test_streaming_preview_crash_recovery_and_zero_resurrection_after_completion(tmp_path: Path):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Crash Recovery Chat"})
        sid = app.state["selectedSessionId"]
        await app.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Partial before hard crash"})
        await app._flush_pending_progress()
        stream_id = app._session(sid)["streamingId"]
        assert streaming_preview.load_all(app.db)[sid]["text"] == "Partial before hard crash"
        # Simulate abrupt crash (close DB & release publishing lock without graceful AppService.close()).
        app.db.close()
        await app.publishing.close()
    finally:
        # Cancel any leftover background tasks without touching DB.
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
        app2._publish(session_ids={sid})
        assert sid not in streaming_preview.load_all(app2.db)

        # Simulate a stale preview row surviving with an ALREADY-COMPLETED streamId:
        # startup MUST ignore and delete it rather than resurrecting a duplicate message!
        streaming_preview.upsert_preview(app2.db, sid, stream_id, "Stale ghost text")
        app2.db.commit()
    finally:
        await app2.close()

    app3 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        msgs = app3._session(sid)["messages"]
        assert sum(m.get("streamId") == stream_id for m in msgs) == 1
        assert all("Stale ghost text" not in m.get("text", "") for m in msgs)
        app3._publish(session_ids={sid})
        assert sid not in streaming_preview.load_all(app3.db)
    finally:
        await app3.close()


async def test_sse_stream_aware_event_ids_advance_without_leaking_internal_fields(
    tmp_path: Path, authenticated_client,
):
    app = await create_app(
        tmp_path, workspace=tmp_path, runtime=Runtime(), voice=False,
        background_updates=False, preload_providers=False,
    )
    service = app["service"]
    await service.history.close()
    await service.diagnostics.close()
    client = await authenticated_client(app)
    await service.dispatch("session.create", {"title": "SSE Stream Chat"})
    sid = service.state["selectedSessionId"]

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

    async with client.get("/api/events") as response:
        assert response.status == 200
        ev0, id0, payload0 = await read_sse_frame(response)
        assert ev0 == "state" and "_ephemeralStream" not in payload0 and "_streamSeq" not in payload0

        # Chunk 1 checkpoints (durable revision + 1).
        await service.on_runtime_event("assistant.delta", {"sessionId": sid, "text": "Part 1"})
        ev1, id1, payload1 = await read_sse_frame(response)
        assert ev1 == "state" and id1 != id0
        assert payload1["sessions"][0]["streaming"] == "Part 1"
        assert "_ephemeralStream" not in payload1 and "_streamSeq" not in payload1

        # Chunk 2 (within 2.0 s window) emits zero-DB ephemeral frame with distinct stream-aware SSE id!
        changes_before = service.db.total_changes
        await service.on_runtime_event("assistant.delta", {"sessionId": sid, "text": " + Part 2"})
        ev2, id2, payload2 = await read_sse_frame(response)
        assert ev2 == "state"
        assert id2.startswith(f"{payload1['revision']}:s")
        assert id2 != id1
        assert payload2["revision"] == payload1["revision"]
        assert payload2["sessions"][0]["streaming"] == "Part 1 + Part 2"
        assert "_ephemeralStream" not in payload2 and "_streamSeq" not in payload2
        assert service.db.total_changes == changes_before
