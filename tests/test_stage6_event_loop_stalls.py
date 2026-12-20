"""Stage 6 regression tests: delegated-agent promotion, catalog limit, durable GC cache, and local-only effective_index refresh."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest

from amplifier_web import (
    effective_index,
    execution,
    execution_working_set,
    resource_roots,
)
from amplifier_web import history_directory_query as query
from amplifier_web.native_catalog import NativeCatalog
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
                    f"nat-{i:04d}",
                    json.dumps({"id": f"nat-{i:04d}", "title": f"Native {i}", "workspace": workspace_path}),
                    f"pub-{i:04d}",
                    workspace_id,
                    workspace_path,
                    f"Native {i}",
                    "",
                    f"native {i}",
                    "",
                    now - 10.0,
                    now - 5.0 + i * 0.001,
                    now - 5.0 + i * 0.001,
                    None,
                    "root",
                    None,
                    1,
                    f"ord-{i:04d}",
                    f"hid-{i:04d}",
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


def _llm_event(sid: str, idx: int, *, turn_id: str = "turn-1") -> dict:
    return {
        "id": f"llm-{idx}",
        "kind": "llm",
        "phase": "completed",
        "endedAt": 1000.0 + idx,
        "producerId": "prod-1",
        "turnId": turn_id,
        "sessionId": sid,
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": 2,
        "usage": {"inputTokens": 100, "outputTokens": 20, "totalTokens": 120, "costUsd": 0.001},
    }


def _worker_event(sid: str, wid: str, *, phase: str = "completed", turn_id: str = "turn-1") -> dict:
    event = {
        "id": wid,
        "kind": "worker",
        "phase": phase,
        "turnId": turn_id,
        "sessionId": sid,
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": 2 if phase == "completed" else 1,
        "label": "Delegated review",
    }
    if phase == "completed":
        event["endedAt"] = 1200.0
    return event


def test_delegated_agent_chat_promotes_to_working_execution_and_preserves_receipts(tmp_path: Path):
    """Chats containing delegated-agent worker rows (liveObservation=True, no producerId)
    must promote to cold SQLite v3 + WorkingExecution, preserve active workers in RAM,
    retire them cleanly on completion, and retain their receipts across reload.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Delegated chat"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            execution.ingest(row, _worker_event(sid, "worker-done-1", phase="completed"))
            execution.ingest(row, _worker_event(sid, "worker-live-2", phase="running"))

            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution"), "delegated-agent chat failed to promote"
            owner = execution_working_set.working(row)
            assert owner is not None
            assert [n["id"] for n in owner.current["nodes"]] == ["worker-live-2"]

            # Complete the running delegated worker and add one more LLM call.
            execution.ingest(row, _worker_event(sid, "worker-live-2", phase="completed"))
            execution.ingest(row, _llm_event(sid, 130))
            assert owner.usage_prefix is not None
            assert owner.current["aggregateUsage"]["calls"] == 131
            assert owner.current["aggregateUsage"]["inputTokens"] == 13100

            app._publish_changes(sessions={sid})
            assert owner.current["nodes"] == []
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            snap = execution_working_set.snapshot(reloaded._session(sid, hydrate=False))
            assert snap["aggregateUsage"]["calls"] == 131
            assert snap["aggregateUsage"]["inputTokens"] == 13100
            retired_by_id = {r["id"]: r for r in snap["retiredUsageNodes"]}
            assert retired_by_id["worker-done-1"]["phase"] == "completed"
            assert retired_by_id["worker-live-2"]["phase"] == "completed"
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_omitted_non_worker_or_canonical_rows_still_refuse_promotion(tmp_path: Path):
    """Only liveObservation worker rows without producerId may be omitted during promotion;
    omitted LLM rows without producerId or canonicalHistory rows must stay resident.
    """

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
            # Live LLM without producerId is dropped by _observed_work() -> must NOT promote.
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
            assert dict.__contains__(row, "execution"), "omitted non-worker row must not promote"
        finally:
            await app.close()

    asyncio.run(scenario())


def test_native_catalog_project_identities_covers_large_projects_over_1024(tmp_path: Path):
    """Projects with >1,024 cached sessions (up to 8,192) use the zero-write in-memory
    identity list instead of falling back to SQLite recovery staging.
    """
    home = tmp_path / "amp-home"
    home.mkdir()
    cat = NativeCatalog(tmp_path / "native-catalog.sqlite3", home)
    project = "-home-user-large-project"
    _insert_native_roots(cat, project, 1200, "ws-1", "/tmp/ws")

    rows = cat.project_identities(project)
    assert rows is not None
    assert len(rows) == 1200
    assert cat.project_identities(project, limit=100) is None


def test_resource_roots_cache_unicode_escape_present_false_and_fail_closed(monkeypatch):
    """resource_roots.references() caches validated row scans, handles unicode-escaped
    $resource keys and present=False globals, respects base overrides, and fails closed
    on corrupted JSON or invalid state_records shapes.
    """
    empty_base = json.dumps({"revision": 0, "sessions": [], "runtimeControl": {}})
    escaped_store = '{"nested":{"\\u0024resource":"aaa111"}}'
    plain_store = '{"nested":{"$resource":"bbb222"}}'
    deleted_global = json.dumps({"present": False, "value": {"$resource": "deleted-must-not-keep"}})
    live_global = json.dumps({"present": True, "value": {"$resource": "ccc333"}})
    session_rec = json.dumps({"id": "s1", "_coldFields": {"messages": {"$resource": "ddd444"}}})

    snap = resource_roots.Snapshot(
        base=empty_base,
        records=(
            ("global", "g_del", deleted_global),
            ("global", "g_live", live_global),
            ("session", "s1", session_rec),
        ),
        stores=(("client_views", (("v1", escaped_store), ("v2", plain_store))),),
    )

    first = resource_roots.references(snap)
    assert first == {"aaa111", "bbb222", "ccc333", "ddd444"}

    # Second call on identical content hits the cache without decoding record/store JSON again.
    decode_calls: list[str] = []
    real_loads = json.loads

    def counted_loads(s, *args, **kwargs):
        decode_calls.append(s)
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(resource_roots.json, "loads", counted_loads)
    second = resource_roots.references(snap)
    assert second == first
    # Only the tiny 53-byte base validation decodes; all 5 record/store rows hit cache.
    assert decode_calls == [empty_base]
    monkeypatch.setattr(resource_roots.json, "loads", real_loads)

    # Legacy base with $resource overridden by a non-resource session record must drop the old ref.
    override_snap = resource_roots.Snapshot(
        base=json.dumps({"revision": 0, "sessions": [{"id": "s1", "messages": {"$resource": "old-ref"}}], "runtimeControl": {}}),
        records=(("session", "s1", json.dumps({"id": "s1", "messages": []})),),
        stores=(),
    )
    assert resource_roots.references(override_snap) == set()

    # Corrupted JSON or invalid shapes must fail closed.
    bad_store = resource_roots.Snapshot(base=empty_base, records=(), stores=(("client_views", (("bad", "{broken"),)),))
    with pytest.raises(json.JSONDecodeError):
        resource_roots.references(bad_store)

    bad_session = resource_roots.Snapshot(
        base=empty_base,
        records=(("session", "s1", json.dumps({"id": "wrong-id"})),),
        stores=(),
    )
    with pytest.raises(ValueError):
        resource_roots.references(bad_session)

    bad_global = resource_roots.Snapshot(
        base=empty_base,
        records=(("global", "g1", json.dumps({"present": "yes", "value": None})),),
        stores=(),
    )
    with pytest.raises(ValueError):
        resource_roots.references(bad_global)


def test_effective_index_refreshes_local_only_on_unrelated_app_writes_and_rebuilds_on_shadow_change(
    tmp_path: Path, monkeypatch
):
    """When native catalog, locations, and shadowed native keys are unchanged, an app.sqlite3
    write refreshes only L:* rows without calling full _rebuild(); adding or removing a
    native shadow key triggers full _rebuild() and matches canonical SQL.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Local chat 1"})
            row = app._session(hydrate=False)
            sid = row["id"]
            app._publish_changes(sessions={sid})

            # Attach a native catalog with root sessions to exercise the native + local split.
            cat = NativeCatalog(tmp_path / "native-catalog.sqlite3", tmp_path / "amp-home")
            _insert_native_roots(cat, "proj-a", 1, app.state["workspaces"][0]["id"], str(tmp_path))
            app.directory.bind(cat)

            full_rebuilds = 0
            orig_rebuild = effective_index._rebuild

            def counted_rebuild(directory):
                nonlocal full_rebuilds
                full_rebuilds += 1
                return orig_rebuild(directory)

            monkeypatch.setattr(effective_index, "_rebuild", counted_rebuild)

            state_all = {**app.state, "sessions": [], "view": {**app.state.get("view", {}), "navChatScope": "all"}}
            first = query.chats(app.directory, state_all, section="shortcuts")
            assert full_rebuilds == 1
            assert {item["id"] for item in first["items"]} >= {sid, "nat-0000"}

            # Unrelated app.sqlite3 write bumps main.data_version / total_changes without changing shadows.
            app.db.execute("INSERT OR REPLACE INTO state_records VALUES('revision', '', '999')")
            app.db.commit()
            second = query.chats(app.directory, state_all, section="shortcuts")
            assert full_rebuilds == 1, "unrelated write should refresh L:* only, not full _rebuild()"
            assert second["items"] == first["items"]

            # Local row title update (same shadow keys) refreshes L:* only and reflects new title!
            app.db.execute("UPDATE history_local_rows SET title='Renamed Local' WHERE id=?", (sid,))
            app.db.commit()
            third = query.chats(app.directory, state_all, section="shortcuts")
            assert full_rebuilds == 1, "local-only update with unchanged shadows should not full _rebuild()"
            titles_by_id = {item["id"]: item["title"] for item in third["items"]}
            assert titles_by_id[sid] == "Renamed Local"
            assert titles_by_id["nat-0000"] == "Native 0"

            # Shadowing native row (proj-a, nat-0000) changes shadow keys -> MUST trigger full _rebuild()
            # so N:["proj-a","nat-0000"] is removed and not duplicated!
            app.db.execute(
                "UPDATE history_local_rows SET native_project='proj-a', native_id='nat-0000' WHERE id=?",
                (sid,),
            )
            app.db.commit()
            fourth = query.chats(app.directory, state_all, section="shortcuts")
            assert full_rebuilds == 2, "shadow key change must trigger full _rebuild()"
            ids_fourth = [item["id"] for item in fourth["items"]]
            assert "nat-0000" not in ids_fourth
            assert sid in ids_fourth

            # Verify exact parity against canonical non-materialized SQL!
            effective_index.set_enabled(False)
            try:
                canonical = query.chats(app.directory, state_all, section="shortcuts")
            finally:
                effective_index.set_enabled(None)
            assert fourth["items"] == canonical["items"]
            assert fourth["total"] == canonical["total"]
        finally:
            await app.close()

    asyncio.run(scenario())
