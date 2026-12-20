"""Stage 6 regression tests: delegated-agent worker storage/promotion, catalog limit, durable GC cache, and snapshot local-only effective_index refresh."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web import browser_detail, effective_index, execution, execution_working_set, resource_roots
from amplifier_web import history_directory_query as query
from amplifier_web.history_directory import HistoryDirectory
from amplifier_web.native_catalog import NativeCatalog
from amplifier_web.performance_diagnostics import PerformanceDiagnostics
from amplifier_web.service import AppService


def _insert_native_roots(cat: NativeCatalog, project: str, count: int, workspace_id: str, workspace_path: str) -> None:
    now = time.time()
    with cat.connect() as db:
        db.executemany(
            "INSERT INTO native_rows("
            "namespace, project, identity, value, public_id, workspace_id, workspace_path, "
            "title, description, title_fold, description_fold, created, recent, updated, "
            "parent_id, kind, purpose, available, ordinal, hidden_id, has_name, name_source, "
            "auto_name, name_revision, name_policy_revision, transcript_mtime, transcript_size, transcript_available"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    cat.namespace,
                    project,
                    f"nat-{i:05d}",
                    json.dumps({"id": f"nat-{i:05d}", "title": f"Native {i}", "workspace": workspace_path}),
                    f"pub-{i:05d}",
                    workspace_id,
                    workspace_path,
                    f"Native {i}",
                    "",
                    f"native {i}",
                    "",
                    now - 10.0,
                    now - 5.0 + i * 0.0001,
                    now - 5.0 + i * 0.0001,
                    None,
                    "root",
                    None,
                    1,
                    f"ord-{i:05d}",
                    f"hid-{i:05d}",
                    1,
                    "auto",
                    1,
                    1,
                    1,
                    now,
                    10,
                    1,
                )
                for i in range(count)
            ],
        )
        db.commit()


def _llm_event(sid: str, idx: int, *, turn_id: str = "turn-1", parent_id: str | None = None, session_id: str | None = None) -> dict:
    event = {
        "id": f"llm-{idx}",
        "kind": "llm",
        "phase": "completed",
        "endedAt": 1000.0 + idx,
        "producerId": "prod-1",
        "turnId": turn_id,
        "sessionId": session_id or sid,
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": 2,
        "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120, "costUsd": 0.001},
    }
    if parent_id is not None:
        event["parentId"] = parent_id
    return event


def _worker_event(
    sid: str,
    wid: str,
    *,
    phase: str = "completed",
    turn_id: str = "turn-1",
    child_session_id: str | None = None,
    revision: int | None = None,
) -> dict:
    event = {
        "id": wid,
        "kind": "worker",
        "phase": phase,
        "turnId": turn_id,
        "sessionId": child_session_id or f"child-{wid}",
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": revision if revision is not None else (2 if phase == "completed" else 1),
        "label": "Delegated review",
    }
    if phase == "completed":
        event["endedAt"] = 1200.0
    return event


def test_delegated_agent_chat_promotes_keeps_ownership_revision_protection_and_usage_prefix(tmp_path: Path):
    """Delegated-agent worker rows (no producerId) are retained as minimal placement nodes
    by _observed_work(), allowing chats to promote to WorkingExecution while preserving:
      1. child LLM delegate ownership in browser_detail.owned_nodes(),
      2. stale revision rejection in execution.ingest() before and after settlement, and
      3. UsagePrefix continuity across worker completion (zero full rebuilds).
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Delegated chat"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")

            execution.ingest(row, _worker_event(sid, "worker-done-1", phase="completed", child_session_id="child-1"))
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i, parent_id="worker-done-1", session_id="child-1"))
            execution.ingest(row, _worker_event(sid, "worker-live-2", phase="running", child_session_id="child-2"))

            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution"), "delegated-agent chat failed to promote"
            owner = execution_working_set.working(row)
            assert owner is not None
            assert [n["id"] for n in owner.current["nodes"]] == ["worker-live-2"]

            # 1. Child LLM delegate ownership survives promotion.
            snap_after_promote = execution_working_set.snapshot(row)
            owned = browser_detail.owned_nodes({"id": sid, "execution": snap_after_promote})
            child_llms = [n for n in owned if n.get("kind") == "llm"]
            assert len(child_llms) == 130
            assert all(n.get("delegate", {}).get("id") == "worker-done-1" for n in child_llms)

            # 2. Stale revision-1 event on completed revision-2 worker is still rejected.
            stale = _worker_event(sid, "worker-done-1", phase="running", child_session_id="child-1", revision=1)
            assert execution.ingest(row, stale) is False

            # 3. Seed UsagePrefix, then complete worker-live-2 and verify UsagePrefix stays intact!
            execution.ingest(row, _llm_event(sid, 130, parent_id="worker-live-2", session_id="child-2"))
            assert owner.usage_prefix is not None
            prefix_before = owner.usage_prefix

            execution.ingest(row, _worker_event(sid, "worker-live-2", phase="completed", child_session_id="child-2"))
            app._publish_changes(sessions={sid})
            assert owner.current["nodes"] == []
            assert owner.usage_prefix is prefix_before, "worker completion should not discard UsagePrefix"
            assert owner.current["aggregateUsage"]["calls"] == 131
            assert owner.current["aggregateUsage"]["inputTokens"] == 13100

            # Stale rev-1 event on newly settled worker-live-2 is also rejected.
            stale2 = _worker_event(sid, "worker-live-2", phase="running", child_session_id="child-2", revision=1)
            assert execution.ingest(row, stale2) is False
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            snap = execution_working_set.snapshot(reloaded._session(sid, hydrate=False))
            assert snap["aggregateUsage"]["calls"] == 131
            assert snap["aggregateUsage"]["inputTokens"] == 13100
            node_ids = {n["id"] for n in snap["nodes"]}
            assert {"worker-done-1", "worker-live-2"} <= node_ids
            retired_by_id = {r["id"]: r for r in snap["retiredUsageNodes"]}
            assert retired_by_id["worker-done-1"]["phase"] == "completed"
            assert retired_by_id["worker-live-2"]["phase"] == "completed"
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_running_idle_and_paused_saved_workers_settle_on_restart_and_resumed_run_id_accepts_fresh_revisions(
    tmp_path: Path,
):
    """Saved worker rows in any LIVE_PHASES state (running, idle, paused) must settle to
    'interrupted' with endedAt on a non-suspended host restart; and when a child resumes
    under a new runId after restart, its fresh per-process revisions (1..N) are accepted
    while same-runId stale revisions are still rejected.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Restart mid-workers"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            for wid, phase, rev in (
                ("worker-running", "running", 2),
                ("worker-idle", "idle", 4),
                ("worker-paused", "paused", 5),
            ):
                evt = _worker_event(sid, wid, phase=phase, child_session_id=f"child-{wid}", revision=rev)
                evt["runId"] = "run-old"
                evt["provider"] = "old-provider"
                evt["model"] = "old-model"
                execution.ingest(row, evt)
            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution")
            ref = dict.get(row, "_coldFields", {}).get("execution", {})
            assert ref.get("pendingObservation") is True
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            reloaded_row = reloaded._session(sid, hydrate=False)
            snap = execution_working_set.snapshot(reloaded_row)
            nodes_by_id = {n["id"]: n for n in snap["nodes"]}
            receipts_by_id = {r["id"]: r for r in snap["retiredUsageNodes"]}
            for wid in ("worker-running", "worker-idle", "worker-paused"):
                assert nodes_by_id[wid]["phase"] == "interrupted" and nodes_by_id[wid].get("endedAt")
                assert receipts_by_id[wid]["phase"] == "interrupted" and receipts_by_id[wid].get("endedAt")

            # Same runId with lower revision is STILL rejected as stale.
            stale_same_run = _worker_event(
                sid, "worker-paused", phase="running", child_session_id="child-worker-paused", revision=1
            )
            stale_same_run["runId"] = "run-old"
            assert execution.ingest(reloaded_row, stale_same_run) is False

            # New runId (resumed child in fresh runtime process) with revision 1..2 IS accepted!
            resumed_running = _worker_event(
                sid, "worker-paused", phase="running", child_session_id="child-worker-paused", revision=1
            )
            resumed_running["runId"] = "run-new"
            assert execution.ingest(reloaded_row, resumed_running) is True
            resumed_done = _worker_event(
                sid, "worker-paused", phase="completed", child_session_id="child-worker-paused", revision=2
            )
            resumed_done["runId"] = "run-new"
            assert execution.ingest(reloaded_row, resumed_done) is True

            # A delayed event from the superseded run-old must be rejected after run-new is admitted.
            delayed_old = _worker_event(
                sid, "worker-paused", phase="running", child_session_id="child-worker-paused", revision=1
            )
            delayed_old["runId"] = "run-old"
            assert execution.ingest(reloaded_row, delayed_old) is False

            reloaded._publish_changes(sessions={sid})
        finally:
            await reloaded.close()

        # Reopen a second time and verify BOTH node and retiredUsageNodes receipt agree on run-new,
        # did not inherit old-provider/old-model, AND delayed run-old is STILL rejected after reopen.
        reopened = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            reopened_row = reopened._session(sid, hydrate=False)
            after = execution_working_set.snapshot(reopened_row)
            w_node = next(n for n in after["nodes"] if n["id"] == "worker-paused")
            w_receipt = next(r for r in after["retiredUsageNodes"] if r["id"] == "worker-paused")
            assert w_node["phase"] == "completed" and w_node["runId"] == "run-new" and w_node["revision"] == 2
            assert w_receipt["phase"] == "completed" and w_receipt["runId"] == "run-new" and w_receipt["revision"] == 2
            assert "provider" not in w_node and "model" not in w_node
            assert "provider" not in w_receipt and "model" not in w_receipt

            # Delayed run-old event MUST still be rejected after reopen (no reliance on in-memory cache).
            delayed_after_reopen = _worker_event(
                sid, "worker-paused", phase="running", child_session_id="child-worker-paused", revision=1
            )
            delayed_after_reopen["runId"] = "run-old"
            assert execution.ingest(reopened_row, delayed_after_reopen) is False

            # Live worker with newer startedAt rejects older-timestamp runId even while running.
            live_newer = _worker_event(sid, "worker-timed", phase="running", child_session_id="child-timed", revision=5)
            live_newer.update(runId="run-newer", startedAt=200.0, runtimeOwnerId="rt-owner-1")
            assert execution.ingest(reopened_row, live_newer) is True
            older_while_live = _worker_event(sid, "worker-timed", phase="running", child_session_id="child-timed", revision=1)
            older_while_live.update(runId="run-older", startedAt=100.0)
            assert execution.ingest(reopened_row, older_while_live) is False
            reloaded_timed = next(
                n for n in execution_working_set.snapshot(reopened_row)["nodes"] if n["id"] == "worker-timed"
            )
            assert reloaded_timed["runId"] == "run-newer" and reloaded_timed["revision"] == 5

            # Saved worker retains runtimeOwnerId so interrupt_runtime_execution settles it on runtime exit.
            reopened._publish_changes(sessions={sid})
            saved_timed = next(
                n for n in execution_working_set.snapshot(reopened_row)["nodes"] if n["id"] == "worker-timed"
            )
            assert saved_timed.get("runtimeOwnerId") == "rt-owner-1"
            execution.interrupt_runtime_execution(reopened_row, "rt-owner-1")
            interrupted_timed = next(
                n for n in execution_working_set.snapshot(reopened_row)["nodes"] if n["id"] == "worker-timed"
            )
            assert interrupted_timed["phase"] == "interrupted"
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_legacy_run_id_less_worker_receipt_upgrade_does_not_leak_old_provider_or_model(tmp_path: Path):
    """Upgrading from a pre-PR retiredUsageNodes worker receipt (no runId, no saved node)
    to a newly admitted named worker run must replace the legacy receipt without leaking
    old provider/model metadata into the new placement.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Legacy receipt upgrade"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            # Pre-PR format: worker receipt in retiredUsageNodes with NO runId and NO saved node.
            row["execution"].setdefault("retiredUsageNodes", []).append(
                {
                    "id": "worker-legacy",
                    "kind": "worker",
                    "phase": "completed",
                    "sessionId": "child-legacy",
                    "rootSessionId": sid,
                    "turnId": "turn-1",
                    "revision": 5,
                    "endedAt": 1000.0,
                    "provider": "old-provider",
                    "model": "old-model",
                }
            )
            app._publish_changes(sessions={sid})
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            row = reloaded._session(sid, hydrate=False)
            run_evt = _worker_event(sid, "worker-legacy", phase="running", child_session_id="child-legacy", revision=1)
            run_evt.update(runId="run-new", startedAt=2000.0)
            assert execution.ingest(row, run_evt) is True
            done_evt = _worker_event(sid, "worker-legacy", phase="completed", child_session_id="child-legacy", revision=2)
            done_evt.update(runId="run-new", startedAt=2000.0, endedAt=2010.0)
            assert execution.ingest(row, done_evt) is True
            reloaded._publish_changes(sessions={sid})
        finally:
            await reloaded.close()

        reopened = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            snap = execution_working_set.snapshot(reopened._session(sid, hydrate=False))
            w_node = next(n for n in snap["nodes"] if n["id"] == "worker-legacy")
            w_receipt = next(r for r in snap["retiredUsageNodes"] if r["id"] == "worker-legacy")
            assert w_node["runId"] == "run-new" and w_node["revision"] == 2 and w_node["phase"] == "completed"
            assert w_receipt["runId"] == "run-new" and w_receipt["revision"] == 2 and w_receipt["phase"] == "completed"
            assert "provider" not in w_node and "model" not in w_node
            assert "provider" not in w_receipt and "model" not in w_receipt
        finally:
            await reopened.close()

    asyncio.run(scenario())


def test_omitted_llm_without_producer_still_refuses_promotion(tmp_path: Path):
    """LLM placements without producerId remain dropped by _observed_work() and refuse promotion."""

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Omitted LLM"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            execution.ingest(
                row,
                {
                    "id": "llm-no-prod",
                    "kind": "llm",
                    "phase": "completed",
                    "endedAt": 1500.0,
                    "turnId": "turn-1",
                    "sessionId": sid,
                    "rootSessionId": sid,
                    "liveObservation": True,
                    "revision": 2,
                },
            )
            app._publish_changes(sessions={sid})
            assert dict.__contains__(row, "execution"), "omitted LLM without producerId must not promote"
        finally:
            await app.close()

    asyncio.run(scenario())


def test_native_catalog_project_identities_8192_boundary(tmp_path: Path):
    """Projects with <=8,192 cached sessions return the bounded list; 8,193+ returns None."""
    home = tmp_path / "amp-home"
    home.mkdir()
    cat = NativeCatalog(tmp_path / "native-catalog.sqlite3", home)

    proj_ok = "-home-user-8192"
    _insert_native_roots(cat, proj_ok, 8192, "ws-1", "/tmp/ws")
    rows_ok = cat.project_identities(proj_ok)
    assert rows_ok is not None and len(rows_ok) == 8192

    proj_over = "-home-user-8193"
    _insert_native_roots(cat, proj_over, 8193, "ws-1", "/tmp/ws")
    assert cat.project_identities(proj_over) is None


def test_resource_roots_carry_forward_cache_and_exact_restore_parity(monkeypatch):
    """resource_roots.references() caches across passes with zero stale retention, handles
    unicode-escaped $resource, present=False globals, global key '$resource', revision
    validation, base overrides, unhashable base IDs, and rejects unknown record kinds.
    """
    empty_base = json.dumps({"revision": 0, "sessions": [], "runtimeControl": {}})
    escaped_store = '{"nested":{"\\u0024resource":"aaa111"}}'
    plain_store = '{"nested":{"$resource":"bbb222"}}'
    deleted_global = json.dumps({"present": False, "value": {"$resource": "deleted-must-not-keep"}})
    live_global = json.dumps({"present": True, "value": {"$resource": "ccc333"}})
    direct_global_ref = json.dumps({"present": True, "value": "direct-global-ref"})
    session_rec = json.dumps({"id": "s1", "_coldFields": {"messages": {"$resource": "ddd444"}}})

    snap = resource_roots.Snapshot(
        base=empty_base,
        records=(
            ("global", "g_del", deleted_global),
            ("global", "g_live", live_global),
            ("global", "$resource", direct_global_ref),
            ("session", "s1", session_rec),
        ),
        stores=(("client_views", (("v1", escaped_store), ("v2", plain_store))),),
    )

    first = resource_roots.references(snap)
    assert first == {"aaa111", "bbb222", "ccc333", "ddd444", "direct-global-ref"}

    # Second call hits carry-forward cache without re-decoding record/store JSON.
    decode_calls: list[str] = []
    real_loads = json.loads

    def counted_loads(s, *args, **kwargs):
        decode_calls.append(s)
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(resource_roots.json, "loads", counted_loads)
    second = resource_roots.references(snap)
    assert second == first
    assert decode_calls == [empty_base]
    monkeypatch.setattr(resource_roots.json, "loads", real_loads)

    # Legacy base with $resource overridden by a non-resource session record must drop the old ref.
    override_snap = resource_roots.Snapshot(
        base=json.dumps({"revision": 0, "sessions": [{"id": "s1", "messages": {"$resource": "old-ref"}}], "runtimeControl": {}}),
        records=(("session", "s1", json.dumps({"id": "s1", "messages": []})),),
        stores=(),
    )
    assert resource_roots.references(override_snap) == set()

    # Unknown record kind must fail closed in BOTH orderings (cold AND after warm store cache).
    poison_text = '{"$resource":"live-store-ref"}'
    poison_snap = resource_roots.Snapshot(
        base=empty_base,
        records=(("store", "", poison_text),),
        stores=(),
    )
    with pytest.raises(ValueError):
        resource_roots.references(poison_snap)
    clean_store_snap = resource_roots.Snapshot(
        base=empty_base,
        records=(),
        stores=(("client_views", (("v1", poison_text),)),),
    )
    assert resource_roots.references(clean_store_snap) == {"live-store-ref"}
    # Reverse order: after warming store cache with poison_text, invalid record still raises!
    with pytest.raises(ValueError):
        resource_roots.references(poison_snap)

    # Empty pass unconditionally clears the carry-forward cache (zero stale retention).
    assert len(resource_roots._PREV_CACHE) > 0
    assert resource_roots.references(resource_roots.Snapshot(base=empty_base, records=(), stores=())) == set()
    assert resource_roots._PREV_CACHE == {}

    # Exact boundary (== _TRAVERSAL_LIMIT accepted, > _TRAVERSAL_LIMIT rejected) on cold & warm,
    # plus malformed container base['revision'] counted toward traversal limit.
    monkeypatch.setattr(resource_roots, "_TRAVERSAL_LIMIT", 20)
    # base contributes 3 containers (state, sessions, runtimeControl);
    # g1 has 10 containers (outer list + 9 children); g2 has 7 (exact total = 20 -> accepted) vs 8 (21 -> rejected).
    rec_10 = json.dumps({"present": True, "value": [[], [], [], [], [], [], [], [], {"$resource": "r1"}]})
    rec_7 = json.dumps({"present": True, "value": [[], [], [], [], [], []]})
    rec_8 = json.dumps({"present": True, "value": [[], [], [], [], [], [], []]})
    exact_limit_snap = resource_roots.Snapshot(
        base=empty_base,
        records=(("global", "g1", rec_10), ("global", "g2", rec_7)),
        stores=(),
    )
    assert resource_roots.references(exact_limit_snap) == {"r1"}  # cold == 20 accepted
    assert resource_roots.references(exact_limit_snap) == {"r1"}  # warm == 20 accepted

    over_limit_snap = resource_roots.Snapshot(
        base=empty_base,
        records=(("global", "g1", rec_10), ("global", "g2", rec_8)),
        stores=(),
    )
    with pytest.raises(ValueError, match="traversal limit"):
        resource_roots.references(over_limit_snap)  # warm g1 + cold g2 == 21 rejected
    with pytest.raises(ValueError, match="traversal limit"):
        resource_roots.references(over_limit_snap)  # cold/warm == 21 rejected

    bad_rev_base = json.dumps({"revision": [[] for _ in range(20)], "sessions": [], "runtimeControl": {}})
    with pytest.raises(ValueError, match="traversal limit"):
        resource_roots.references(resource_roots.Snapshot(base=bad_rev_base, records=(), stores=()))
    monkeypatch.setattr(resource_roots, "_TRAVERSAL_LIMIT", 1_000_000)

    # Unhashable base session ID must fail closed just like state_records.restore().
    unhashable_base = resource_roots.Snapshot(
        base=json.dumps({"sessions": [{"id": []}]}),
        records=(),
        stores=(),
    )
    with pytest.raises(TypeError):
        resource_roots.references(unhashable_base)

    # Explicit revision overlay lower than base revision must fail closed just like restore().
    bad_rev = resource_roots.Snapshot(
        base=json.dumps({"revision": 9, "sessions": [], "runtimeControl": {}}),
        records=(("revision", "", "1"),),
        stores=(),
    )
    with pytest.raises(ValueError):
        resource_roots.references(bad_rev)

    # Corrupted JSON or invalid record shapes must fail closed.
    with pytest.raises(json.JSONDecodeError):
        resource_roots.references(
            resource_roots.Snapshot(base=empty_base, records=(), stores=(("client_views", (("bad", "{broken"),)),))
        )
    with pytest.raises(ValueError):
        resource_roots.references(
            resource_roots.Snapshot(base=empty_base, records=(("session", "s1", json.dumps({"id": "wrong"})),), stores=())
        )
    with pytest.raises(ValueError):
        resource_roots.references(
            resource_roots.Snapshot(base=empty_base, records=(("global", "g1", json.dumps({"present": "yes", "value": None})),), stores=())
        )


def test_effective_index_snapshot_local_refresh_and_rw_same_connection_native_safety(tmp_path: Path, monkeypatch):
    """On a read-only snapshot connection (ShellQueryModel), unrelated app.sqlite3 writes
    and local edits refresh only L:* rows while shadow changes trigger full _rebuild().
    On a read-write connection, same-connection writes to history_native still trigger
    full _rebuild() so native rows never go stale.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Local chat 1"})
            row = app._session(hydrate=False)
            sid = row["id"]
            app._publish_changes(sessions={sid})

            nat_path = tmp_path / "native-catalog.sqlite3"
            cat = NativeCatalog(nat_path, tmp_path / "amp-home")
            _insert_native_roots(cat, "proj-a", 1, app.state["workspaces"][0]["id"], str(tmp_path))
            app.directory.bind(cat)

            state_all = {**app.state, "sessions": [], "view": {**app.state.get("view", {}), "navChatScope": "all"}}

            # --- Part A: Read-write connection catches same-connection history_native writes ---
            rw_first = query.chats(app.directory, state_all, section="shortcuts")
            assert {item["id"]: item["title"] for item in rw_first["items"]}["nat-00000"] == "Native 0"

            app.db.execute(
                "UPDATE history_native.native_rows SET title='Changed On Same Conn' WHERE project='proj-a' AND identity='nat-00000'"
            )
            app.db.commit()
            rw_second = query.chats(app.directory, state_all, section="shortcuts")
            assert {item["id"]: item["title"] for item in rw_second["items"]}["nat-00000"] == "Changed On Same Conn"

            # --- Part B: Read-only snapshot connection uses local-only L:* refresh ---
            app_db_path = tmp_path / "app" / "app.sqlite3"
            ro_db = sqlite3.connect(app_db_path.as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None)
            ro_db.row_factory = sqlite3.Row
            ro_db.execute("ATTACH DATABASE ? AS history_native", (nat_path.as_uri() + "?mode=ro",))
            try:
                owner = SimpleNamespace(db=ro_db, _state=state_all, performance_diagnostics=PerformanceDiagnostics())
                snap_dir = HistoryDirectory(owner, db=ro_db, snapshot=True)
                snap_dir._native_path, snap_dir._native_namespace = str(nat_path), cat.namespace
                snap_dir._allow_snapshot_temp = True
                snap_dir._live_values = {}
                snap_dir._live_notices = {}
                snap_dir._frozen_state = state_all

                full_rebuilds = 0
                orig_rebuild = effective_index._rebuild

                def counted_rebuild(directory):
                    nonlocal full_rebuilds
                    full_rebuilds += 1
                    return orig_rebuild(directory)

                monkeypatch.setattr(effective_index, "_rebuild", counted_rebuild)

                def run_snapshot_chats():
                    ro_db.execute("BEGIN")
                    try:
                        out = query.chats(snap_dir, state_all, section="shortcuts")
                        ro_db.execute("COMMIT")
                        return out
                    except BaseException:
                        if ro_db.in_transaction:
                            ro_db.execute("ROLLBACK")
                        raise

                first = run_snapshot_chats()
                assert full_rebuilds == 1
                assert {item["id"] for item in first["items"]} >= {sid, "nat-00000"}

                # External unrelated write to app.sqlite3 -> local-only refresh (NO full _rebuild!).
                app.db.execute("INSERT OR REPLACE INTO state_records VALUES('revision', '', '999')")
                app.db.commit()
                second = run_snapshot_chats()
                assert full_rebuilds == 1, "unrelated write should refresh L:* only"
                assert second["items"] == first["items"]

                # External local row title edit (same shadow keys) -> local-only refresh!
                app.db.execute("UPDATE history_local_rows SET title='Renamed Local' WHERE id=?", (sid,))
                app.db.commit()
                third = run_snapshot_chats()
                assert full_rebuilds == 1, "local edit with unchanged shadows should refresh L:* only"
                titles = {item["id"]: item["title"] for item in third["items"]}
                assert titles[sid] == "Renamed Local"
                assert titles["nat-00000"] == "Changed On Same Conn"

                # Shadowing native row changes shadow keys -> MUST full _rebuild()!
                app.db.execute(
                    "UPDATE history_local_rows SET native_project='proj-a', native_id='nat-00000' WHERE id=?",
                    (sid,),
                )
                app.db.commit()
                fourth = run_snapshot_chats()
                assert full_rebuilds == 2, "shadow key change must trigger full _rebuild()"
                ids_fourth = [item["id"] for item in fourth["items"]]
                assert "nat-00000" not in ids_fourth
                assert sid in ids_fourth

                # Exact parity with canonical non-materialized SQL.
                effective_index.set_enabled(False)
                try:
                    canonical = run_snapshot_chats()
                finally:
                    effective_index.set_enabled(None)
                assert fourth["items"] == canonical["items"]
                assert fourth["total"] == canonical["total"]
            finally:
                ro_db.close()
        finally:
            await app.close()

    asyncio.run(scenario())
