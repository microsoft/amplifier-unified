"""Comprehensive differential, rollback, window, and lifecycle tests for Stage 2A.1 SQLite execution store."""
from __future__ import annotations

import copy
import random
from pathlib import Path

import pytest

from amplifier_web import execution_records, execution_store
from amplifier_web.cold_display import MARKER, ColdRecord, cold_snapshot, detached, execution_reference, load
from amplifier_web.execution import ensure_turn, ingest, refresh_session_usage
from amplifier_web.execution_windows import selection
from amplifier_web.execution_working_set import recent_turns, turns_for_inputs, working
from amplifier_web.service import AppService
from amplifier_web.state_records import save_working
from test_service import Runtime


@pytest.fixture
def sqlite_execution_enabled():
    execution_store.set_enabled(True)
    try:
        yield
    finally:
        execution_store.set_enabled(None)


def _make_node(idx: int, turn_id: str | None, *, phase: str = "completed", kind: str = "tool",
               producer: str | None = None, tokens: int = 10) -> dict:
    row = {
        "id": f"n-{idx}",
        "kind": kind,
        "phase": phase,
        "name": f"step-{idx}",
        "summary": f"summary-{idx}",
    }
    if turn_id is not None:
        row["turnId"] = turn_id
    if producer is not None:
        row["producerId"] = producer
    if kind == "llm":
        row["usage"] = {"inputTokens": tokens, "outputTokens": tokens // 2, "totalTokens": tokens + tokens // 2}
    return row


def _make_turn(idx: int, *, phase: str = "completed", lifecycle: str | None = None) -> dict:
    row = {"id": f"t-{idx}", "inputId": f"t-{idx}", "phase": phase, "prompt": f"prompt-{idx}"}
    if lifecycle is not None:
        row["lifecycle"] = lifecycle
    return row


def _random_mutation(rng: random.Random, step: int, known_nodes: list[str], known_turns: list[str],
                     next_node: int, next_turn: int):
    changes = {"nodes": {}, "turns": {}, "retiredUsageNodes": {}}
    op = rng.choice(["append_node", "update_node", "delete_node", "append_turn", "update_turn", "receipt"])
    if op == "append_node":
        tid = rng.choice([*known_turns, None])
        phase = rng.choice(["running", "completed", "failed"])
        kind = rng.choice(["tool", "llm"])
        node = _make_node(next_node, tid, phase=phase, kind=kind,
                          producer="p-1" if kind == "llm" and phase == "running" else None,
                          tokens=rng.randint(10, 500))
        changes["nodes"][execution_records.key("nodes", node)] = node
        known_nodes.append(node["id"])
        next_node += 1
    elif op == "update_node" and known_nodes:
        nid = rng.choice(known_nodes)
        idx = int(nid.split("-")[1])
        phase = rng.choice(["running", "completed", "outcome_unknown"])
        node = _make_node(idx, rng.choice([*known_turns, None]), phase=phase,
                          kind=rng.choice(["tool", "llm"]),
                          producer="p-2" if phase == "running" else None,
                          tokens=rng.randint(10, 500))
        changes["nodes"][execution_records.key("nodes", node)] = node
    elif op == "delete_node" and known_nodes:
        nid = rng.choice(known_nodes)
        known_nodes.remove(nid)
        changes["nodes"][execution_records.key("nodes", {"id": nid})] = None
    elif op == "append_turn":
        turn = _make_turn(next_turn, phase=rng.choice(["running", "completed"]),
                          lifecycle=rng.choice([None, "voice"]))
        changes["turns"][execution_records.key("turns", turn)] = turn
        known_turns.append(turn["id"])
        next_turn += 1
    elif op == "update_turn" and known_turns:
        tid = rng.choice(known_turns)
        idx = int(tid.split("-")[1])
        turn = _make_turn(idx, phase=rng.choice(["running", "completed"]),
                          lifecycle=rng.choice([None, "voice"]))
        changes["turns"][execution_records.key("turns", turn)] = turn
    else:
        rid = f"r-{rng.randint(0, 4)}"
        if rng.random() < 0.25:
            changes["retiredUsageNodes"][execution_records.key("retiredUsageNodes", {"id": rid})] = None
        else:
            rec = {"id": rid, "sessionId": None, "kind": "llm",
                   "phase": rng.choice(["running", "completed"]),
                   "producerId": "p-ret", "revision": step + 1,
                   "usage": {"totalTokens": rng.randint(1, 200)}}
            changes["retiredUsageNodes"][execution_records.key("retiredUsageNodes", rec)] = rec
    return changes, next_node, next_turn


def test_differential_fuzz_v3_sqlite_matches_v2_radix_trie(tmp_path: Path):
    """Randomized 120-step differential check: v3 SQLite must match v2 radix trie exactly."""
    app_v2 = AppService(tmp_path / "v2", workspace=tmp_path, runtime=Runtime())
    app_v3 = AppService(tmp_path / "v3", workspace=tmp_path, runtime=Runtime())
    try:
        owner = ("sess-fuzz",)
        initial = {
            "currentTurnId": "t-0",
            "nodes": [_make_node(i, "t-0", phase="running" if i == 4 else "completed") for i in range(5)],
            "turns": [_make_turn(0, phase="running")],
            "retiredUsageNodes": [
                {"id": "r-0", "sessionId": None, "kind": "llm", "phase": "completed", "revision": 1,
                 "usage": {"totalTokens": 42}}
            ],
        }
        execution_store.set_enabled(False)
        ref_v2 = execution_records.import_tree(app_v2.db, owner, copy.deepcopy(initial))
        app_v2.db.commit()

        execution_store.set_enabled(True)
        ref_v3 = execution_records.import_tree(app_v3.db, owner, copy.deepcopy(initial))
        app_v3.db.commit()
        assert ref_v3["executionProjection"] == 3
        assert ref_v3["$sqliteExecution"] == "sess-fuzz"

        rng = random.Random(20260420)
        next_node, next_turn = 5, 1
        known_nodes, known_turns = [f"n-{i}" for i in range(5)], ["t-0"]

        for step in range(120):
            changes, next_node, next_turn = _random_mutation(
                rng, step, known_nodes, known_turns, next_node, next_turn
            )
            fields = {"currentTurnId": known_turns[-1] if known_turns else None, "step": step}
            execution_store.set_enabled(False)
            ref_v2 = execution_records.replace_records(app_v2.db, ref_v2, copy.deepcopy(changes), fields=fields, owner=owner)
            app_v2.db.commit()

            execution_store.set_enabled(True)
            ref_v3 = execution_records.replace_records(app_v3.db, ref_v3, copy.deepcopy(changes), fields=fields, owner=owner)
            app_v3.db.commit()

            for flag in ("pendingObservation", "pendingWork", "pendingVoice", "unassignedNodes"):
                assert ref_v3[flag] == ref_v2[flag]
            assert execution_records.materialize(app_v3.db, ref_v3, owner=owner) == execution_records.materialize(
                app_v2.db, ref_v2, owner=owner
            )
            assert execution_records.read_active(app_v3.db, ref_v3, owner=owner) == execution_records.read_active(
                app_v2.db, ref_v2, owner=owner
            )
            assert execution_records.read_usage(app_v3.db, ref_v3, owner=owner) == execution_records.read_usage(
                app_v2.db, ref_v2, owner=owner
            )
            if step % 10 == 0:
                w2 = execution_records.read_window(app_v2.db, ref_v2, "nodes", start=0, limit=50, owner=owner)
                w3 = execution_records.read_window(app_v3.db, ref_v3, "nodes", start=0, limit=50, owner=owner)
                assert w3 == w2
                for entry in w3["rows"][:5]:
                    assert execution_records.rank(app_v3.db, ref_v3, "nodes", entry["ordinal"], owner=owner) == (
                        execution_records.rank(app_v2.db, ref_v2, "nodes", entry["ordinal"], owner=owner)
                    )
    finally:
        execution_store.set_enabled(None)
        app_v2.db.close()
        app_v3.db.close()


def test_rollback_atomicity_and_non_reusable_incarnation(tmp_path: Path, sqlite_execution_enabled):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        owner = ("sess-rb",)
        tree = {
            "currentTurnId": "t-0",
            "nodes": [_make_node(0, "t-0")],
            "turns": [_make_turn(0)],
            "retiredUsageNodes": [],
        }
        ref1 = execution_store.import_tree(app.db, owner, tree)
        app.db.commit()

        app.db.execute("BEGIN IMMEDIATE")
        new_node = _make_node(1, "t-0", phase="running")
        execution_store.replace_records(
            app.db, ref1, {"nodes": {execution_records.key("nodes", new_node): new_node}}, owner=owner
        )
        app.db.rollback()
        assert [n["id"] for n in execution_store.materialize(app.db, ref1, owner=owner)["nodes"]] == ["n-0"]

        app.db.execute("BEGIN IMMEDIATE")
        ref2 = execution_store.replace_records(
            app.db, ref1, {"nodes": {execution_records.key("nodes", new_node): new_node}}, owner=owner
        )
        app.db.commit()
        assert [n["id"] for n in execution_store.materialize(app.db, ref2, owner=owner)["nodes"]] == ["n-0", "n-1"]

        execution_store.delete_session(app.db, "sess-rb")
        app.db.commit()
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            execution_store.materialize(app.db, ref2, owner=owner)

        ref3 = execution_store.import_tree(app.db, owner, tree)
        app.db.commit()
        assert ref3["incarnation"] > ref2["incarnation"]
        with pytest.raises(ValueError, match="different owner or unsupported format"):
            execution_store.materialize(app.db, ref2, owner=owner)
    finally:
        app.db.close()


def test_v3_rejects_tuple_embedded_resources_and_enforces_shared_window_budget_and_generation(
    tmp_path: Path, sqlite_execution_enabled,
):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        # Tuple-wrapped $resource (serialized as JSON array) must also be rejected!
        tuple_bad = {
            "nodes": [{"id": "n-tuple", "kind": "tool", "blob": ({"$resource": "a" * 64, "bytes": 100},)}],
            "turns": [],
            "retiredUsageNodes": [],
        }
        with pytest.raises(ValueError, match="embedded \\$resource"):
            execution_store.import_tree(app.db, ("sess-tuple",), tuple_bad)

        # Shared 4 MiB ExecutionWindow budget must bound cumulative reads across slices AND exact().
        big_tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0)],
            "nodes": [
                {"id": "n-0", "turnId": "t-0", "kind": "tool", "phase": "completed", "body": "a" * (3 * 1024 * 1024)},
                {"id": "n-1", "turnId": "t-0", "kind": "tool", "phase": "completed", "body": "b" * (3 * 1024 * 1024)},
                {"id": "n-2", "turnId": "t-0", "kind": "tool", "phase": "completed", "body": "c" * (5 * 1024 * 1024)},
            ],
            "retiredUsageNodes": [],
        }
        ref = execution_store.import_tree(app.db, ("sess-big",), big_tree)
        app.db.commit()
        row = ColdRecord({"id": "sess-big", MARKER: {"execution": ref}}, app.db)
        win = selection(row)
        assert win is not None
        assert win[0]["id"] == "n-0"
        with pytest.raises(ValueError, match="exceeds its byte budget"):
            _ = win[1]

        win2 = selection(row)
        with pytest.raises(ValueError, match="exceeds its byte budget"):
            win2.exact("n-2")

        # Generation check: concurrent write invalidates open ExecutionWindow, detached(),
        # selection(detached()), and readonly(detached()) (no mixed-generation reads!).
        from amplifier_web.execution_working_set import readonly
        small_tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0, phase="running")],
            "nodes": [_make_node(0, "t-0", phase="completed"), _make_node(1, "t-0", phase="running")],
            "retiredUsageNodes": [],
        }
        sref = execution_store.import_tree(app.db, ("sess-gen",), small_tree)
        app.db.commit()
        srow = ColdRecord({"id": "sess-gen", MARKER: {"execution": sref}}, app.db)
        _w = working(srow)
        assert _w is not None
        open_win = selection(srow)
        snap = cold_snapshot(srow)
        det = detached(srow)

        # Ownerless detached row and re-detached row must BOTH preserve the original
        # generation fence and reject mixed-generation reads after commit.
        ownerless = ColdRecord({"id": "sess-gen", MARKER: {"execution": sref}}, app.db)
        det_ownerless = detached(ownerless)
        det_nested = detached(det)

        updated_node0 = {**_make_node(0, "t-0", phase="completed"), "summary": "after-commit-0"}
        updated_node1 = {**_make_node(1, "t-0", phase="running"), "summary": "after-commit-1"}
        execution_store.replace_records(
            app.db, sref, {
                "nodes": {
                    execution_records.key("nodes", updated_node0): updated_node0,
                    execution_records.key("nodes", updated_node1): updated_node1,
                }
            }, owner=("sess-gen",),
        )
        app.db.commit()

        # Re-detaching an already-stale detached row MUST inherit its original fence.
        det_after_commit = detached(det)
        assert snap["execution"]["nodes"][0]["summary"] == "summary-0"
        with pytest.raises(ValueError, match="changed during selection"):
            _ = open_win[0]
        with pytest.raises(ValueError, match="changed during selection"):
            _ = det["execution"]
        with pytest.raises(ValueError, match="changed during selection"):
            selection(det)
        with pytest.raises(ValueError, match="changed during selection"):
            readonly(det)
        with pytest.raises(ValueError, match="changed during selection"):
            readonly(det_ownerless)
        with pytest.raises(ValueError, match="changed during selection"):
            selection(det_nested)
        with pytest.raises(ValueError, match="changed during selection"):
            readonly(det_nested)
        with pytest.raises(ValueError, match="changed during selection"):
            selection(det_after_commit)
        with pytest.raises(ValueError, match="changed during selection"):
            readonly(det_after_commit)

        # Oversized fields JSON (>4 MiB) must be rejected by ReadBudget BEFORE fetching value text.
        huge_fields_tree = {
            "currentTurnId": "t-0",
            "bigMeta": "m" * (5 * 1024 * 1024),
            "turns": [_make_turn(0)],
            "nodes": [_make_node(0, "t-0")],
            "retiredUsageNodes": [],
        }
        hf_ref = execution_store.import_tree(app.db, ("sess-hf",), huge_fields_tree)
        app.db.commit()
        hf_row = ColdRecord({"id": "sess-hf", MARKER: {"execution": hf_ref}}, app.db)
        with pytest.raises(ValueError, match="exceeds its byte budget"):
            selection(hf_row)
    finally:
        app.db.close()


def test_v2_to_v3_migration_preserves_ordinals_and_falls_back_on_embedded_resource(tmp_path: Path):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        owner = ("sess-v2",)
        tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0)],
            "nodes": [_make_node(0, "t-0"), _make_node(1, "t-0"), _make_node(2, "t-0")],
            "retiredUsageNodes": [],
        }
        execution_store.set_enabled(False)
        ref_v2 = execution_records.import_tree(app.db, owner, tree)
        # Delete ordinal 0 in v2 so surviving ordinals are [1, 2] with next == 3.
        ref_v2 = execution_records.replace_records(
            app.db, ref_v2, {"nodes": {execution_records.key("nodes", {"id": "n-0"}): None}}, owner=owner
        )
        app.db.commit()

        execution_store.set_enabled(True)
        ref_v3 = execution_store.import_v2(app.db, owner, ref_v2)
        app.db.commit()
        meta = execution_store.selection_metadata(app.db, ref_v3, "nodes", owner=owner)
        assert meta["next"] == 3 and meta["count"] == 2
        w3 = execution_store.read_window(app.db, ref_v3, "nodes", start=0, limit=10, owner=owner)
        assert [r["ordinal"] for r in w3["rows"]] == [1, 2]
        assert [r["value"]["id"] for r in w3["rows"]] == ["n-1", "n-2"]

        # Legacy v2 record with an embedded $resource keeps v2 cleanly instead of failing stage().
        res_owner = ("sess-res",)
        execution_store.set_enabled(False)
        res_v2 = execution_records.import_tree(
            app.db, res_owner, {
                "currentTurnId": "t-0",
                "turns": [_make_turn(0)],
                "nodes": [{"id": "n-res", "turnId": "t-0", "kind": "tool", "phase": "completed",
                           "payload": {"$resource": "b" * 64, "bytes": 12}}],
                "retiredUsageNodes": [],
            },
        )
        app.db.commit()
        row = ColdRecord({"id": "sess-res", MARKER: {"execution": res_v2}}, app.db)
        execution_store.set_enabled(True)
        w = working(row)
        staged = w.stage()
        assert staged["executionProjection"] == 2
        # Newly introduced mutation with embedded $resource on an existing v3 session
        # must roll back its speculative savepoint and fall back cleanly to v2!
        v3_row = ColdRecord({"id": "sess-v2", MARKER: {"execution": ref_v3}}, app.db)
        w3 = working(v3_row)
        w3.current["nodes"].append({
            "id": "n-new-res", "turnId": "t-0", "kind": "tool", "phase": "completed",
            "payload": {"$resource": "c" * 64, "bytes": 42},
        })
        fallback_ref = w3.stage()
        assert fallback_ref["executionProjection"] == 2
        assert any(n["id"] == "n-new-res" for n in execution_records.materialize(app.db, fallback_ref, owner=owner)["nodes"])
    finally:
        execution_store.set_enabled(None)
        app.db.close()


async def test_cold_display_retire_is_atomic_on_save_failure_and_skips_unchanged_reimport(
    tmp_path: Path, sqlite_execution_enabled, monkeypatch,
):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "Atomic Retire"})
        sid = app.state["selectedSessionId"]
        session = app._session(sid)
        big_tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0)],
            "nodes": [{**_make_node(i, "t-0"), "summary": "x" * 1200} for i in range(25)],
            "retiredUsageNodes": [],
        }
        v3_ref = execution_store.import_tree(app.db, (sid,), big_tree)
        app.db.commit()
        dict.pop(session, "execution", None)
        dict.setdefault(session, MARKER, {})["execution"] = v3_ref
        app._publish(session_ids={sid})
        assert v3_ref["incarnation"] == 1

        # Unselect sid so ColdDisplay.retire() does not protect it as active selection.
        app._state["selectedSessionId"] = None

        # Hydrate execution in memory (without retaining a local alias so Python 3.13
        # exclusively_owned() allows retirement), then retire with NO edits:
        # must reuse incarnation 1 without rewriting SQLite rows!
        session["execution"]
        assert dict.__contains__(session, "execution")
        monkeypatch.setattr(app.cold_display, "RECENT_LIMIT", 0)
        app.cold_display.retire(force=True)
        assert not dict.__contains__(session, "execution")
        assert dict.get(session, MARKER, {})["execution"]["incarnation"] == 1

        # Now hydrate, mutate execution, and inject a _save() failure during retire():
        # SQLite incarnation MUST roll back to 1 so the durable pointer stays readable!
        # Also verify the resident reference stays intact without dangling refcounts.
        session["execution"]["nodes"][0]["summary"] = "mutated-" + ("y" * 1200)
        orig_save = app._save

        def failing_save(*a, **kw):
            raise OSError("injected save failure during retire")

        monkeypatch.setattr(app, "_save", failing_save)
        with pytest.raises(OSError, match="injected save failure"):
            app.cold_display.retire(force=True)
        monkeypatch.setattr(app, "_save", orig_save)

        # Durable pointer and SQLite meta MUST still agree on incarnation 1!
        assert app.db.execute("SELECT incarnation FROM execution_meta WHERE session_id=?", (sid,)).fetchone()[0] == 1
        assert load(app.db, v3_ref)["nodes"][0]["summary"] == "x" * 1200
    finally:
        await app.close()


async def test_v3_end_to_end_v1_migration_window_restart_and_native_drop_cleanup(
    tmp_path: Path, sqlite_execution_enabled,
):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "SQLite V3 Chat"})
        sid = app.state["selectedSessionId"]
        session = app._session(sid)

        # Seed a real v1 cold execution reference, then mutate through WorkingExecution so it migrates v1 -> v3.
        seed_tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0)],
            "nodes": [_make_node(i, "t-0") for i in range(15)],
            "retiredUsageNodes": [],
        }
        v1_ref = execution_reference(app.db, seed_tree)
        assert v1_ref["executionProjection"] == 1
        app.db.commit()
        dict.pop(session, "execution", None)
        dict.setdefault(session, MARKER, {})["execution"] = v1_ref

        owner = working(session)
        assert owner is not None
        ensure_turn(session, "t-1", "second turn")
        ingest(session, {"id": "call-99", "turnId": "t-1", "kind": "tool", "phase": "running", "label": "bash", "revision": 1})
        refresh_session_usage(session)
        app._publish(session_ids={sid})

        ref_after = dict.get(session, MARKER, {}).get("execution")
        assert ref_after is not None and ref_after["executionProjection"] == 3
        assert "$resource" not in ref_after

        win = selection(session)
        assert win is not None
        assert len(win) == 16
        assert win[-1]["id"] == "call-99"
        assert len(recent_turns(session, limit=5)) == 2
        assert len(turns_for_inputs(session, {"t-1"})) == 1
        assert app.db.execute("SELECT MAX(version) FROM storage_layout").fetchone()[0] == 2

        artifacts_before = len(list((state_dir / "artifacts").glob("*.json"))) if (state_dir / "artifacts").exists() else 0
        ingest(session, {"id": "call-99", "turnId": "t-1", "kind": "tool", "phase": "completed", "label": "bash", "revision": 2})
        app._publish(session_ids={sid})
        artifacts_after = len(list((state_dir / "artifacts").glob("*.json"))) if (state_dir / "artifacts").exists() else 0
        assert artifacts_after - artifacts_before <= 1

        # A failed _publish (after WorkingExecution.stage() runs SAVEPOINT) must roll back
        # SQLite execution rows and generation completely without early top-level commit!
        gen_before = app.db.execute("SELECT generation FROM execution_meta WHERE session_id=?", (sid,)).fetchone()[0]
        from amplifier_web import state_records as sr
        orig_sw = sr.save_working

        def fail_sw(*a, **kw):
            raise RuntimeError("injected save_working failure")

        sr.save_working = fail_sw
        try:
            ingest(session, {"id": "call-rolled-back", "turnId": "t-1", "kind": "tool", "phase": "running", "label": "bash", "revision": 1})
            with pytest.raises(RuntimeError, match="injected save_working failure"):
                app._publish(session_ids={sid})
        finally:
            sr.save_working = orig_sw
        assert app.db.execute("SELECT generation FROM execution_meta WHERE session_id=?", (sid,)).fetchone()[0] == gen_before
        assert app.db.execute(
            "SELECT COUNT(*) FROM execution_rows WHERE session_id=? AND identity=?",
            (sid, execution_records.key("nodes", {"id": "call-rolled-back"})),
        ).fetchone()[0] == 0
    finally:
        await app.close()

    # Cold restart: verify v3 execution loads cleanly and dropping the session record purges SQLite rows.
    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        reopened = app2._session(sid, hydrate=False)
        assert isinstance(reopened, ColdRecord)
        reloaded_ref = dict.get(reopened, MARKER, {}).get("execution")
        assert reloaded_ref["executionProjection"] == 3
        full = load(app2.db, reloaded_ref)
        assert any(n["id"] == "call-99" for n in full["nodes"])
        assert len(full["turns"]) == 2

        # Simulating a non-customized native drop (omitted from references, not in deleted)
        # must ALSO purge execution_meta and execution_rows atomically.
        app2._state["sessions"] = [s for s in app2._state["sessions"] if s["id"] != sid]
        save_working(app2.db, app2._state, {}, {sid})
        app2.db.commit()
        assert app2.db.execute("SELECT COUNT(*) FROM execution_meta WHERE session_id=?", (sid,)).fetchone()[0] == 0
        assert app2.db.execute("SELECT COUNT(*) FROM execution_rows WHERE session_id=?", (sid,)).fetchone()[0] == 0
        assert app2.db.execute("SELECT next_incarnation FROM execution_incarnations WHERE session_id=?", (sid,)).fetchone()[0] >= 2
    finally:
        await app2.close()
