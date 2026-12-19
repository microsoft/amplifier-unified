"""Stage 5b regression tests: live-observed ColdRecord execution promotion & hydrate=False hot paths."""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from amplifier_web import execution, execution_working_set
from amplifier_web.service import AppService


def _llm_event(
    sid: str,
    idx: int,
    *,
    phase: str = "completed",
    input_tokens: int = 100,
    output_tokens: int = 20,
    cost: float = 0.001,
    turn_id: str = "turn-1",
) -> dict:
    event = {
        "id": f"llm-{idx}",
        "kind": "llm",
        "phase": phase,
        "producerId": "prod-1",
        "turnId": turn_id,
        "sessionId": sid,
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": 2 if phase == "completed" else 1,
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
            "costUsd": cost,
        },
    }
    if phase == "completed":
        event["endedAt"] = 1000.0 + idx
    return event


def _tool_event(
    sid: str,
    name: str,
    *,
    phase: str = "completed",
    turn_id: str = "turn-1",
    tool_input: dict | None = None,
    output: str | None = "ok",
) -> dict:
    event = {
        "id": name,
        "kind": "tool",
        "phase": phase,
        "label": "read_file",
        "tool": "read_file",
        "toolCallId": f"tc-{name}",
        "toolObservationId": str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
        "turnId": turn_id,
        "sessionId": sid,
        "rootSessionId": sid,
        "liveObservation": True,
        "revision": 2 if phase == "completed" else 1,
        "input": tool_input or {"path": "/a"},
    }
    if phase == "completed":
        event["endedAt"] = 1001.0
        event["output"] = output
    return event


def test_live_ingested_cold_record_promotes_and_preserves_active_fields(tmp_path: Path):
    """Active chats grown via execution.ingest() promote to SQLite v3 + WorkingExecution
    once crossing the SQLite threshold, preserving active live fields and exact UsagePrefix totals.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Live chat"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")

            for i in range(40):
                execution.ingest(row, _llm_event(sid, i))
                for j in range(3):
                    execution.ingest(row, _tool_event(sid, f"tool-{i}-{j}"))

            # Active running tool with live input must survive promotion verbatim.
            execution.ingest(
                row,
                _tool_event(sid, "tool-live", phase="running", tool_input={"command": "pytest -q"}),
            )
            assert dict.__contains__(row, "execution")

            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution"), "expected promotion to cold SQLite v3"
            owner = execution_working_set.working(row)
            assert owner is not None
            assert len(owner.current["nodes"]) == 1
            assert owner.current["nodes"][0]["id"] == "tool-live"
            assert owner.current["nodes"][0]["input"] == {"command": "pytest -q"}

            # Complete the running tool and ingest one more LLM call on WorkingExecution + UsagePrefix.
            execution.ingest(
                row,
                _tool_event(sid, "tool-live", phase="completed", tool_input={"command": "pytest -q"}, output="done"),
            )
            execution.ingest(row, _llm_event(sid, 40, input_tokens=500, output_tokens=50, cost=0.005))
            assert owner.usage_prefix is not None
            assert owner.current["aggregateUsage"]["calls"] == 41
            assert owner.current["aggregateUsage"]["inputTokens"] == 40 * 100 + 500
            assert owner.current["aggregateUsage"]["outputTokens"] == 40 * 20 + 50

            app._publish_changes(sessions={sid})
            assert len(owner.current["nodes"]) == 0, "settled nodes should retire from WorkingExecution RAM"
            assert execution_working_set.counts(row) == (162, 1)
        finally:
            await app.close()

        # Verify exact reload parity from SQLite after clean shutdown.
        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            reloaded_row = reloaded._session(sid, hydrate=False)
            snap = execution_working_set.snapshot(reloaded_row)
            assert len(snap["nodes"]) == 162
            assert snap["aggregateUsage"]["calls"] == 41
            assert snap["aggregateUsage"]["inputTokens"] == 4500
            assert snap["aggregateUsage"]["outputTokens"] == 850
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_completed_live_tree_promotes_cleanly_without_attaching_working_set(tmp_path: Path):
    """When all turns and nodes are settled at commit time, promotion leaves execution cold
    without attaching WorkingExecution until the next turn mutates it.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Settled chat"})
            row = app._session(hydrate=False)
            sid = row["id"]
            tree = execution.ensure_turn(row, "turn-1")
            for i in range(40):
                execution.ingest(row, _llm_event(sid, i))
                for j in range(3):
                    execution.ingest(row, _tool_event(sid, f"tool-{i}-{j}"))
            tree["turns"][0]["phase"] = "completed"
            tree["turns"][0]["endedAt"] = 1050.0
            del tree

            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution")
            assert getattr(row, "_working_execution", None) is None

            # Next turn attaches WorkingExecution and preserves cumulative usage totals.
            execution.ensure_turn(row, "turn-2")
            execution.ingest(row, _llm_event(sid, 40, input_tokens=250, output_tokens=25, turn_id="turn-2"))
            owner = execution_working_set.working(row)
            assert owner is not None
            assert owner.current["aggregateUsage"]["calls"] == 41
            assert owner.current["aggregateUsage"]["inputTokens"] == 4250
        finally:
            await app.close()

    asyncio.run(scenario())


def test_non_promotable_trees_stay_resident_without_data_loss(tmp_path: Path):
    """Borrowed aliases, trees with a transient plan, non-liveObservation lossy rows, and
    non-canonical retiredUsageNodes entries must stay resident instead of losing data.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            # Case 1: borrowed external alias prevents promotion.
            await app.dispatch("session.create", {"title": "Borrowed"})
            row_alias = app._session(hydrate=False)
            sid_alias = row_alias["id"]
            execution.ensure_turn(row_alias, "turn-1")
            for i in range(130):
                execution.ingest(row_alias, _llm_event(sid_alias, i))
            borrowed = row_alias["execution"]
            app._publish_changes(sessions={sid_alias})
            assert dict.__contains__(row_alias, "execution")
            assert row_alias["execution"] is borrowed
            del borrowed

            # Case 2: transient plan prevents promotion and is preserved.
            await app.dispatch("session.create", {"title": "With plan"})
            row_plan = app._session(hydrate=False)
            sid_plan = row_plan["id"]
            execution.ensure_turn(row_plan, "turn-1")
            for i in range(130):
                execution.ingest(row_plan, _llm_event(sid_plan, i))
            row_plan["execution"]["plan"] = {"steps": [{"id": "s1", "status": "pending"}]}
            app._publish_changes(sessions={sid_plan})
            assert dict.__contains__(row_plan, "execution")
            assert row_plan["execution"]["plan"] == {"steps": [{"id": "s1", "status": "pending"}]}

            # Case 3: non-canonical retiredUsageNodes entry not superseded by a live node.
            await app.dispatch("session.create", {"title": "Custom retired"})
            row_ret = app._session(hydrate=False)
            sid_ret = row_ret["id"]
            execution.ensure_turn(row_ret, "turn-1")
            for i in range(130):
                execution.ingest(row_ret, _llm_event(sid_ret, i))
            row_ret["execution"].setdefault("retiredUsageNodes", []).append(
                {
                    "id": "custom-retired",
                    "kind": "llm",
                    "phase": "completed",
                    "sessionId": sid_ret,
                    "customExtraField": "must-not-drop",
                }
            )
            app._publish_changes(sessions={sid_ret})
            assert dict.__contains__(row_ret, "execution")
            assert any(
                r.get("customExtraField") == "must-not-drop"
                for r in row_ret["execution"]["retiredUsageNodes"]
            )
        finally:
            await app.close()

    asyncio.run(scenario())


def test_metadata_hot_actions_do_not_rehydrate_promoted_execution(tmp_path: Path):
    """Routine actions (session.warm, session.inspect, approval.respond) must keep a
    promoted cold SQLite v3 execution cold instead of re-hydrating it into plain RAM.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Hot actions"})
            row = app._session(hydrate=False)
            sid = row["id"]
            execution.ensure_turn(row, "turn-1")
            for i in range(40):
                execution.ingest(row, _llm_event(sid, i))
                for j in range(3):
                    execution.ingest(row, _tool_event(sid, f"tool-{i}-{j}"))
            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution")

            await app.dispatch("session.warm", {"id": sid})
            assert not dict.__contains__(row, "execution"), "session.warm hydrated execution"

            await app.dispatch("session.inspect", {"id": sid})
            assert not dict.__contains__(row, "execution"), "session.inspect hydrated execution"

            # Add pending approvals and respond both without and with a comment.
            row["approvals"].append(
                {
                    "id": "apr-1",
                    "status": "pending",
                    "prompt": "Allow read?",
                    "options": ["allow", "deny"],
                }
            )
            row["approvals"].append(
                {
                    "id": "apr-2",
                    "status": "pending",
                    "prompt": "Allow write?",
                    "options": ["allow", "deny"],
                }
            )
            await app.dispatch("approval.respond", {"sessionId": sid, "id": "apr-1", "decision": "allow"})
            assert not dict.__contains__(row, "execution"), "approval.respond hydrated execution"

            await app.dispatch(
                "approval.respond",
                {"sessionId": sid, "id": "apr-2", "decision": "deny", "comment": "Not now"},
            )
            assert not dict.__contains__(row, "execution"), "approval.respond with comment hydrated execution"

            # Browser snapshots (both detail-projected and explicit session_id full reads)
            # must also keep the live ColdRecord cold and WorkingExecution intact.
            snap = app.browser_state()
            assert any(s["id"] == sid for s in snap["sessions"])
            assert not dict.__contains__(row, "execution"), "browser_state() hydrated execution"

            full_snap = app.browser_state(session_id=sid)
            assert any(s["id"] == sid and len(s["execution"]["nodes"]) == 160 for s in full_snap["sessions"])
            assert not dict.__contains__(row, "execution"), "browser_state(session_id=...) hydrated execution"
        finally:
            await app.close()

    asyncio.run(scenario())
