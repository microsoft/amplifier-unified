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

            # Verify zero ColdRecord.__getitem__('execution') hydrations across all hot actions
            # and default browser_state() (not merely post-save re-promotion).
            from amplifier_web.cold_display import ColdRecord

            hydrated_keys: list[str] = []
            orig_getitem = ColdRecord.__getitem__

            def spy_getitem(self, key):
                if self is row and key == "execution" and not dict.__contains__(self, "execution"):
                    hydrated_keys.append(key)
                return orig_getitem(self, key)

            ColdRecord.__getitem__ = spy_getitem
            try:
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

                snap = app.browser_state()
                assert any(s["id"] == sid for s in snap["sessions"])
                assert not dict.__contains__(row, "execution"), "browser_state() hydrated execution"
                assert hydrated_keys == [], f"unexpected live ColdRecord execution hydrations: {hydrated_keys}"
            finally:
                ColdRecord.__getitem__ = orig_getitem
        finally:
            await app.close()

    asyncio.run(scenario())


def test_running_llm_promoted_and_completed_never_reverts_retired_receipt(tmp_path: Path):
    """Promoting while an LLM call is phase='running', completing it, and publishing
    two subsequent saves must keep the durable retiredUsageNodes receipt 'completed'
    with final usage (never reverting to stale 'running').
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "In-flight LLM"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(40):
                execution.ingest(row, _llm_event(sid, i))
                for j in range(3):
                    execution.ingest(row, _tool_event(sid, f"tool-{i}-{j}"))

            # Start an in-flight LLM call BEFORE promotion.
            execution.ingest(
                row,
                _llm_event(sid, 99, phase="running", input_tokens=100, output_tokens=0, cost=0.0),
            )
            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution")
            owner = execution_working_set.working(row)
            assert owner is not None

            # Complete the in-flight LLM call and save.
            execution.ingest(
                row,
                _llm_event(sid, 99, phase="completed", input_tokens=500, output_tokens=80, cost=1.25),
            )
            app._publish_changes(sessions={sid})

            # Perform a second unrelated mutation and save (previously re-wrote stale running receipt).
            execution.ingest(row, _tool_event(sid, "tool-after", phase="completed"))
            app._publish_changes(sessions={sid})

            snap_in_mem = execution_working_set.snapshot(row)
            receipt_in_mem = next(r for r in snap_in_mem["retiredUsageNodes"] if r["id"] == "llm-99")
            assert receipt_in_mem["phase"] == "completed"
            assert receipt_in_mem["usage"]["inputTokens"] == 500
            assert receipt_in_mem["usage"]["costUsd"] == 1.25
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            reloaded_row = reloaded._session(sid, hydrate=False)
            snap = execution_working_set.snapshot(reloaded_row)
            receipt = next(r for r in snap["retiredUsageNodes"] if r["id"] == "llm-99")
            assert receipt["phase"] == "completed"
            assert receipt["usage"]["inputTokens"] == 500
            assert receipt["usage"]["costUsd"] == 1.25
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_voice_accounting_lifecycle_and_matching_key_custom_retired_receipt(tmp_path: Path):
    """Voice accounting fields (voiceSeconds, usageFinalized) must survive active->settled
    promotion, retirement, subsequent ingests, and reload; matching-key custom retired
    receipts and non-preserved usage contributions must refuse promotion.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            # Case 1: running liveObservation voice LLM promoted, then completed, retired, and rebuilt.
            await app.dispatch("session.create", {"title": "Voice lifecycle"})
            row_voice = app._session(hydrate=False)
            sid_voice = row_voice["id"]
            row_voice["status"] = "working"
            execution.ensure_turn(row_voice, "turn-1")
            for i in range(129):
                execution.ingest(row_voice, _llm_event(sid_voice, i))
            voice_evt = _llm_event(sid_voice, 200, phase="running", input_tokens=0, output_tokens=0, cost=0.0)
            voice_evt["usage"]["voiceSeconds"] = 12.0
            voice_evt["usage"]["usageFinalized"] = False
            execution.ingest(row_voice, voice_evt)
            del voice_evt
            app._publish_changes(sessions={sid_voice})
            assert not dict.__contains__(row_voice, "execution"), "voice chat should promote cleanly"

            # Complete the voice LLM, publish twice (retiring it from RAM), then ingest another LLM.
            done_evt = _llm_event(sid_voice, 200, phase="completed", input_tokens=0, output_tokens=0, cost=0.0)
            done_evt["usage"]["voiceSeconds"] = 12.0
            done_evt["usage"]["usageFinalized"] = True
            execution.ingest(row_voice, done_evt)
            del done_evt
            app._publish_changes(sessions={sid_voice})
            app._publish_changes(sessions={sid_voice})

            execution.ingest(row_voice, _llm_event(sid_voice, 201))
            owner = execution_working_set.working(row_voice)
            assert owner is not None
            assert owner.current["aggregateUsage"].get("voiceSeconds") == 12.0
            app._publish_changes(sessions={sid_voice})

            # Case 2: higher-revision retired receipt with custom field matching a live node key.
            await app.dispatch("session.create", {"title": "Matching key custom retired"})
            row_ret = app._session(hydrate=False)
            sid_ret = row_ret["id"]
            execution.ensure_turn(row_ret, "turn-1")
            for i in range(130):
                execution.ingest(row_ret, _llm_event(sid_ret, i))
            row_ret["execution"].setdefault("retiredUsageNodes", []).append(
                {
                    "id": "llm-0",
                    "kind": "llm",
                    "phase": "completed",
                    "sessionId": sid_ret,
                    "revision": 10,
                    "custom": "keep",
                }
            )
            app._publish_changes(sessions={sid_ret})
            assert dict.__contains__(row_ret, "execution"), "matching-key custom retired row must not promote"
            kept = next(r for r in row_ret["execution"]["retiredUsageNodes"] if r["id"] == "llm-0")
            assert kept.get("custom") == "keep"
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            snap = execution_working_set.snapshot(reloaded._session(sid_voice, hydrate=False))
            assert snap["aggregateUsage"].get("voiceSeconds") == 12.0
            voice_receipt = next(r for r in snap["retiredUsageNodes"] if r["id"] == "llm-200")
            assert voice_receipt["usage"]["voiceSeconds"] == 12.0
            assert voice_receipt["usage"]["usageFinalized"] is True
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_borrowed_retired_receipt_alias_keeps_identity_and_persists_late_edit(tmp_path: Path):
    """When a caller holds a borrowed alias to a WorkingExecution retiredUsageNodes row
    (via execution_working_set.exact), committed() must preserve its identity and persist
    subsequent late mutations.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Borrowed receipt alias"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            app._publish_changes(sessions={sid})
            assert not dict.__contains__(row, "execution")

            borrowed = execution_working_set.exact(
                row, "retiredUsageNodes", {"id": "llm-0", "sessionId": sid}
            )
            assert borrowed is not None
            borrowed_usage = borrowed["usage"]
            app._publish_changes(sessions={sid})

            owner = execution_working_set.working(row)
            assert owner is not None
            in_owner = next(r for r in owner.current["retiredUsageNodes"] if r["id"] == "llm-0")
            assert in_owner is borrowed, "borrowed receipt lost object identity across save"

            borrowed_usage["inputTokens"] = 777
            app._publish_changes(sessions={sid})
            del borrowed, borrowed_usage, in_owner
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            snap = execution_working_set.snapshot(reloaded._session(sid, hydrate=False))
            saved_receipt = next(r for r in snap["retiredUsageNodes"] if r["id"] == "llm-0")
            assert saved_receipt["usage"]["inputTokens"] == 777
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_browser_detail_project_resident_vs_cold_parity_all_overlay_modes(tmp_path: Path):
    """browser_detail.project() must match resident output for default, message-overlay,
    and combined-overlay modes, and leak zero _cold* keys across all four overlay modes.
    """
    from copy import deepcopy

    from amplifier_web import browser_detail

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Overlay parity"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["messages"] = [
                {"id": "m1", "role": "user", "text": "hello " + "x" * 70000, "createdAt": 1000.0},
                {"id": "m2", "role": "assistant", "text": "world", "createdAt": 1005.0},
            ]
            tree = execution.ensure_turn(row, "turn-1", started_at=1001.0)
            for i in range(40):
                evt = _llm_event(sid, i)
                evt["startedAt"] = 1001.0 + i * 0.01
                evt["endedAt"] = 1001.005 + i * 0.01
                execution.ingest(row, evt)
                for j in range(3):
                    tevt = _tool_event(sid, f"tool-{i}-{j}")
                    tevt["startedAt"] = 1001.0 + i * 0.01
                    execution.ingest(row, tevt)
            tree["turns"][0]["phase"] = "completed"
            tree["turns"][0]["endedAt"] = 1004.0
            del tree, evt, tevt
            app._publish_changes(sessions={sid})
            # Select another session so cold_display.retire() cools messages on `row`.
            await app.dispatch("session.create", {"title": "Other"})
            app.cold_display.RECENT_LIMIT = 0
            app.cold_display.retire(force=True)
            assert app.cold_display.is_cold(row)
            assert not dict.__contains__(row, "messages")
            assert not dict.__contains__(row, "execution")

            resident_copy = deepcopy(row)
            msg_overlay = {"messages": [{"id": "m2", "role": "assistant", "text": "world", "createdAt": 1005.0}]}
            wrk_overlay = {"execution": {"nodes": [], "turns": [], "segments": [], "detailsDeferred": True}}

            for m_ov in (None, msg_overlay):
                for w_ov in (None, wrk_overlay):
                    cold_out = browser_detail.project(row, message_overlay=m_ov, work_overlay=w_ov)
                    res_out = browser_detail.project(resident_copy, message_overlay=m_ov, work_overlay=w_ov)
                    assert not any(k.startswith("_cold") for k in cold_out), f"_cold* leaked: {[k for k in cold_out if k.startswith('_cold')]}"
                    if w_ov is None or m_ov is not None:
                        assert cold_out == res_out, f"mismatch for message_overlay={m_ov is not None}, work_overlay={w_ov is not None}"
            assert not dict.__contains__(row, "messages")
            assert not dict.__contains__(row, "execution")
        finally:
            await app.close()

    asyncio.run(scenario())


def test_transient_local_ref_retry_promotes_after_release(tmp_path: Path):
    """A transient stack-frame reference during the first SQLite save must not permanently
    block promotion once the reference is released and the tree continues mutating.
    """
    from amplifier_web.execution_preparation import _EXCLUSIVE_RETRY_INTERVAL

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Transient ref"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))

            # Hold a temporary alias during the initial SQLite commit.
            transient = row["execution"]
            app._publish_changes(sessions={sid})
            assert dict.__contains__(row, "execution")
            del transient

            # Further mutations eventually retry exclusive ownership and promote.
            for step in range(_EXCLUSIVE_RETRY_INTERVAL + 2):
                execution.ingest(row, _llm_event(sid, 130 + step))
                app._publish_changes(sessions={sid})
                if not dict.__contains__(row, "execution"):
                    break
            assert not dict.__contains__(row, "execution"), "expected promotion after transient ref release"
        finally:
            await app.close()

    asyncio.run(scenario())


def test_capacity_admission_at_threshold_promotes_immediately(tmp_path: Path):
    """When step 128 arrives through capacity.admission() (default budget disabled),
    cleared local references must allow immediate promotion to SQLite v3 + WorkingExecution.
    """
    from amplifier_web import capacity

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Capacity step 128"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(127):
                execution.ingest(row, _llm_event(sid, i))
            assert dict.__contains__(row, "execution")

            result = await capacity.admission(
                app,
                sid,
                {
                    "call": {
                        "id": "llm-128",
                        "kind": "llm",
                        "phase": "running",
                        "producerId": "prod-1",
                        "turnId": "turn-1",
                        "sessionId": sid,
                        "rootSessionId": sid,
                        "liveObservation": True,
                        "revision": 1,
                    }
                },
            )
            assert result["allowed"] is True
            assert not dict.__contains__(row, "execution"), "step-128 capacity admission failed to promote"
            owner = execution_working_set.working(row)
            assert owner is not None
            assert any(n["id"] == "llm-128" for n in owner.current["nodes"])
        finally:
            await app.close()

    asyncio.run(scenario())


def test_active_retired_receipt_without_node_still_releases_finished_steps_after_restart(tmp_path: Path):
    """A restarted WorkingExecution with an active retiredUsageNodes receipt (e.g. an idle
    delegated worker whose display node was not saved) must still release finished steps from
    RAM on subsequent commits instead of appearing permanently borrowed.
    """

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Active retired worker"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(130):
                execution.ingest(row, _llm_event(sid, i))
            # Persist an active retired receipt with no matching saved node (no producerId
            # so restore_observation leaves it active across restart, exercising _staged_retired).
            row["execution"].setdefault("retiredUsageNodes", []).append(
                {
                    "id": "retired-active-1",
                    "kind": "llm",
                    "phase": "running",
                    "sessionId": sid,
                    "rootSessionId": sid,
                    "turnId": "turn-1",
                    "revision": 1,
                }
            )
            app._publish_changes(sessions={sid})
        finally:
            await app.close()

        reloaded = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            row = reloaded._session(sid, hydrate=False)
            row["status"] = "working"
            for i in range(130, 145):
                execution.ingest(row, _llm_event(sid, i))
                execution.ingest(row, _tool_event(sid, f"tool-post-{i}"))
                reloaded._publish_changes(sessions={sid})
            owner = execution_working_set.working(row)
            assert owner is not None
            assert owner.current["nodes"] == [], (
                f"completed steps leaked in WorkingExecution RAM: {len(owner.current['nodes'])}"
            )
            assert any(r["id"] == "retired-active-1" for r in owner.current["retiredUsageNodes"])
        finally:
            await reloaded.close()

    asyncio.run(scenario())


def test_latched_refusal_mutation_cannot_promote_equal_replacement_and_canonical_retired_matches(tmp_path: Path):
    """Mutating a borrowed tree during the ownership-refusal interval must not inherit stale
    promotable=True onto an equal-content replacement tree; and _canonical_retired() must
    enforce the same strict usageFinalized bool validation as accounting_projection().
    """
    import copy

    from amplifier_web.execution_preparation import ExecutionPreparation
    from amplifier_web.session_projection import accounting_projection

    async def scenario():
        app = AppService(data_dir=tmp_path / "app", workspace=tmp_path)
        try:
            await app.dispatch("session.create", {"title": "Latched mutation"})
            row = app._session(hydrate=False)
            sid = row["id"]
            row["status"] = "working"
            execution.ensure_turn(row, "turn-1")
            for i in range(129):
                execution.ingest(row, _llm_event(sid, i))

            borrowed = row["execution"]
            app._publish_changes(sessions={sid})
            assert dict.__contains__(row, "execution")

            # Mutate during refusal latch with a matching-key custom retired row.
            borrowed.setdefault("retiredUsageNodes", []).append(
                {
                    "id": "llm-0",
                    "kind": "llm",
                    "phase": "completed",
                    "sessionId": sid,
                    "revision": 10,
                    "custom": "keep",
                }
            )
            app._publish_changes(sessions={sid})
            assert dict.__contains__(row, "execution")

            # Replace with an equal-content deepcopy (different object id) and publish.
            replacement = copy.deepcopy(borrowed)
            del borrowed
            row["execution"] = replacement
            del replacement
            app._publish_changes(sessions={sid})
            assert dict.__contains__(row, "execution"), "replacement with custom retired row must not promote"
            kept = next(r for r in row["execution"]["retiredUsageNodes"] if r["id"] == "llm-0")
            assert kept.get("custom") == "keep"

            # Verify _canonical_retired fast path matches accounting_projection on usageFinalized.
            retired = [
                {
                    "id": f"r-{i}",
                    "kind": "llm",
                    "phase": "completed",
                    "sessionId": sid,
                    "usage": {"inputTokens": 10, "usageFinalized": True if i == 0 else (1 if i == 1 else "false")},
                }
                for i in range(128)
            ]
            tree = {"nodes": [], "turns": [], "retiredUsageNodes": retired}
            prep = ExecutionPreparation()
            pending = {}
            inline_tree, ref = prep.stored(app.db, {"id": "check-canon"}, tree, pending, use_sqlite=False)
            from amplifier_web.cold_display import load as load_cold

            stored_tree = inline_tree if inline_tree is not None else load_cold(app.db, ref)
            canonical_retired = accounting_projection(tree)
            assert stored_tree["retiredUsageNodes"] == canonical_retired
            assert stored_tree["retiredUsageNodes"][0]["usage"]["usageFinalized"] is True
            assert "usageFinalized" not in stored_tree["retiredUsageNodes"][1]["usage"]
            assert "usageFinalized" not in stored_tree["retiredUsageNodes"][2]["usage"]
        finally:
            await app.close()

    asyncio.run(scenario())
