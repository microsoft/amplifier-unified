"""Comprehensive differential, rollback, window, and lifecycle tests for Stage 2A.1 SQLite execution store."""
from __future__ import annotations

import copy
import random
from pathlib import Path

import pytest

from amplifier_web import execution_records, execution_store
from amplifier_web.cold_display import MARKER, ColdRecord, load
from amplifier_web.execution import ensure_turn, ingest, refresh_session_usage
from amplifier_web.execution_windows import selection
from amplifier_web.execution_working_set import recent_turns, turns_for_inputs, working
from amplifier_web.service import AppService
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
        next_node = 5
        next_turn = 1
        known_nodes = [f"n-{i}" for i in range(5)]
        known_turns = ["t-0"]

        for step in range(120):
            changes = {"nodes": {}, "turns": {}, "retiredUsageNodes": {}}
            op = rng.choice(["append_node", "update_node", "delete_node", "append_turn", "update_turn", "receipt"])
            if op == "append_node":
                tid = rng.choice([*known_turns, None])
                phase = rng.choice(["running", "completed", "failed"])
                kind = rng.choice(["tool", "llm"])
                node = _make_node(next_node, tid, phase=phase, kind=kind,
                                  producer="p-1" if kind == "llm" and phase == "running" else None,
                                  tokens=rng.randint(10, 500))
                key = execution_records.key("nodes", node)
                changes["nodes"][key] = node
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

            fields = {"currentTurnId": known_turns[-1] if known_turns else None, "step": step}
            execution_store.set_enabled(False)
            ref_v2 = execution_records.replace_records(app_v2.db, ref_v2, copy.deepcopy(changes), fields=fields, owner=owner)
            app_v2.db.commit()

            execution_store.set_enabled(True)
            ref_v3 = execution_records.replace_records(app_v3.db, ref_v3, copy.deepcopy(changes), fields=fields, owner=owner)
            app_v3.db.commit()

            # Every summary flag must match v2 bit-for-bit!
            for flag in ("pendingObservation", "pendingWork", "pendingVoice", "unassignedNodes"):
                assert ref_v3[flag] == ref_v2[flag], f"Step {step} flag {flag} mismatch: v3={ref_v3} v2={ref_v2}"

            # Materialized tree, active set, usage, window, and rank must match v2 exactly!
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

        # Stage a mutation then roll back SQLite; rows and generation must revert atomically.
        app.db.execute("BEGIN IMMEDIATE")
        new_node = _make_node(1, "t-0", phase="running")
        execution_store.replace_records(
            app.db, ref1, {"nodes": {execution_records.key("nodes", new_node): new_node}}, owner=owner
        )
        app.db.rollback()
        mat = execution_store.materialize(app.db, ref1, owner=owner)
        assert [n["id"] for n in mat["nodes"]] == ["n-0"]

        # Retry the same mutation and commit cleanly.
        app.db.execute("BEGIN IMMEDIATE")
        ref2 = execution_store.replace_records(
            app.db, ref1, {"nodes": {execution_records.key("nodes", new_node): new_node}}, owner=owner
        )
        app.db.commit()
        assert [n["id"] for n in execution_store.materialize(app.db, ref2, owner=owner)["nodes"]] == ["n-0", "n-1"]

        # Deleting and re-importing allocates a strictly newer incarnation so stale ref2 fails loud.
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


def test_v3_rejects_embedded_resources_and_enforces_window_byte_budget(tmp_path: Path, sqlite_execution_enabled):
    app = AppService(tmp_path / "state", workspace=tmp_path, runtime=Runtime())
    try:
        bad_tree = {
            "nodes": [{"id": "n-bad", "kind": "tool", "blob": {"$resource": "a" * 64, "bytes": 100}}],
            "turns": [],
            "retiredUsageNodes": [],
        }
        with pytest.raises(ValueError, match="embedded \\$resource"):
            execution_store.import_tree(app.db, ("sess-bad",), bad_tree)

        big_tree = {
            "nodes": [{"id": f"n-{i}", "kind": "tool", "phase": "completed", "body": "x" * 2048} for i in range(10)],
            "turns": [],
            "retiredUsageNodes": [],
        }
        ref = execution_store.import_tree(app.db, ("sess-big",), big_tree)
        app.db.commit()
        with pytest.raises(ValueError, match="exceeds its byte budget"):
            execution_store.read_window(app.db, ref, "nodes", start=0, limit=10, owner=("sess-big",), max_bytes=3000)
    finally:
        app.db.close()


async def test_v3_end_to_end_working_set_window_restart_and_deletion(tmp_path: Path, sqlite_execution_enabled):
    state_dir = tmp_path / "state"
    app = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        await app.dispatch("session.create", {"title": "SQLite V3 Chat"})
        sid = app.state["selectedSessionId"]
        session = app._session(sid)

        # Seed a v1 cold execution reference, then mutate through WorkingExecution so it migrates to v3.
        seed_tree = {
            "currentTurnId": "t-0",
            "turns": [_make_turn(0)],
            "nodes": [_make_node(i, "t-0") for i in range(15)],
            "retiredUsageNodes": [],
        }
        v3_ref = execution_store.import_tree(app.db, (sid,), seed_tree)
        app.db.commit()
        dict.pop(session, "execution", None)
        dict.setdefault(session, MARKER, {})["execution"] = v3_ref

        # WorkingExecution + ExecutionWindow + turns_for_inputs + recent_turns all operate natively on v3.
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

        # Verify storage_layout bumped to 2 when v3 committed.
        layout = app.db.execute("SELECT MAX(version) FROM storage_layout").fetchone()[0]
        assert layout == 2

        # Verify zero new execution artifact files were needed for the incremental save.
        artifacts_before = len(list((state_dir / "artifacts").glob("*.json"))) if (state_dir / "artifacts").exists() else 0
        ingest(session, {"id": "call-99", "turnId": "t-1", "kind": "tool", "phase": "completed", "label": "bash", "revision": 2})
        app._publish(session_ids={sid})
        artifacts_after = len(list((state_dir / "artifacts").glob("*.json"))) if (state_dir / "artifacts").exists() else 0
        # At most viewPayload may change if summary booleans flipped; execution itself writes 0 blobs.
        assert artifacts_after - artifacts_before <= 1
    finally:
        await app.close()

    # Cold restart: verify v3 execution loads cleanly and deletes cleanly with session!
    app2 = AppService(state_dir, workspace=tmp_path, runtime=Runtime())
    try:
        reopened = app2._session(sid, hydrate=False)
        assert isinstance(reopened, ColdRecord)
        reloaded_ref = dict.get(reopened, MARKER, {}).get("execution")
        assert reloaded_ref["executionProjection"] == 3
        full = load(app2.db, reloaded_ref)
        assert any(n["id"] == "call-99" for n in full["nodes"])
        assert len(full["turns"]) == 2

        # Deleting the session purges execution_meta and execution_rows cleanly.
        from amplifier_web.state_records import save_working
        app2._state["sessions"] = [s for s in app2._state["sessions"] if s["id"] != sid]
        save_working(app2.db, app2._state, {}, set(), deleted={sid})
        app2.db.commit()
        assert app2.db.execute("SELECT COUNT(*) FROM execution_meta WHERE session_id=?", (sid,)).fetchone()[0] == 0
        assert app2.db.execute("SELECT COUNT(*) FROM execution_rows WHERE session_id=?", (sid,)).fetchone()[0] == 0
        # Incarnation counter remains so a future recreate never reuses incarnation 1.
        assert app2.db.execute("SELECT next_incarnation FROM execution_incarnations WHERE session_id=?", (sid,)).fetchone()[0] >= 2
    finally:
        await app2.close()
