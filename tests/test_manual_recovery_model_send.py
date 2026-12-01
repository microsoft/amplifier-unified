"""Ordinary worker admission after a retained, unknown manual recovery.

The maintained native fixture supplies ownership and offline HTTP. Selection,
Send admission, the live loop, Context, and provider request construction are
real. This does not qualify a browser, live account, or provider service.
"""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from amplifier_module_loop_live.runtime import Input
from amplifier_web.context_continuity import digest
from amplifier_web.runtime_worker import Worker
from test_context_continuity import (
    RecoveryWire, append_recovery_evidence, ordinary_recovery_case,
)


async def test_new_human_send_changes_model_without_replaying_unknown_manual_recovery(
        tmp_path, monkeypatch):
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "home"))
    source = {"instance": "openai", "model": "gpt-6.2-sol", "effort": "high"}
    target = {**source, "model": "gpt-6.1-sol"}
    wire = RecoveryWire()
    wire.epoch = wire.stop_revision = 1
    publications = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", publications.append)

    async with ordinary_recovery_case(tmp_path / "native", wire, live=True,
            selection=source, provider_config={"base_url": "https://offline.invalid/v1"}) as case:
        worker = Worker()
        worker.session, worker.runtime, worker.controls = case.session, case.runtime, case.controls
        worker.activation_gate, worker.activation = case.gate, case.activation
        worker.shared_handle = SimpleNamespace(owner=None)
        worker.start_config = {"interruptionRevision": 1}
        case.runtime.capture_activation = case.gate.current
        case.runtime.observer = worker.observe
        coordinator = case.session.coordinator
        coordinator.register_capability("web.context_transition.input", worker.transition_input)
        coordinator.register_capability("web.provider_catalog", {
            "connectionKeys": {"openai": "same-test-account"}})
        worker.capture_manager_failures()
        token = case.gate.bind(case.activation)
        try:
            worker.execution = asyncio.create_task(case.session.execute(""))
        finally:
            case.gate.reset(token)

        async def command(identity, **arguments):
            await worker.command({"id": identity, **arguments})
            replies = [row for row in publications
                       if row.get("op") == "reply" and row.get("id") == identity]
            assert len(replies) == 1
            assert "error" not in replies[0], replies[0]
            return replies[0]["result"]

        async def send(identity, text):
            sequence = case.runtime.sequence
            reply = await command("command-" + identity, op="send", input_id=identity,
                                  text=text, interruptionRevision=wire.epoch)
            assert reply["accepted"] is True
            terminal = await case.runtime.wait_for(lambda event:
                event["type"] in {"generation.finished", "generation.failed"}
                and event.get("sequence", 0) > sequence
                and identity in event.get("input_ids", []), timeout=10)
            return terminal

        try:
            assert (await send("seed", "SEED-EFFECT: preserve ORBIT."))["type"] == "generation.finished"
            await append_recovery_evidence(case.context, ["source"])
            assert (await send("source", "Establish the GPT 6.2 checkpoint."))["type"] == "generation.finished"
            await case.checkpoint()
            checkpoint = json.loads(case.adapter.path.read_bytes())
            assert checkpoint["summary"] and checkpoint["identity"]["model"] == source["model"]
            await append_recovery_evidence(case.context, [str(i) for i in range(10)])
            originals = copy.deepcopy(await case.context.get_messages())

            # Reproduce the legacy durable shape, using only synthetic history.
            # The missing kind/call ledger does not prove the old call had no
            # effect. Its progress is retained evidence, never new input.
            legacy = {"commandId": "old-manual", "state": "unknown",
                "code": "recovery_outcome_unknown", "interruptionRevision": 1,
                "targetBytes": 1_500_000,
                "contract": {"version": 1, "sha256": digest(case.controls.recovery_contract())},
                "identity": copy.deepcopy(checkpoint["identity"]),
                "sourceRevision": {"messages": len(originals), "sha256": digest(originals)},
                "progress": copy.deepcopy(checkpoint), "completedParts": 9}
            journal = {"version": 1, "current": "old-manual", "attempts": {"old-manual": legacy}}
            case.adapter.recovery_path.write_text(json.dumps(journal), encoding="utf-8")
            case.adapter._journal = None  # Observe the actual durable record on the next Send.
            old_digest = digest(legacy)

            # A new explicit choice and human input carry the current Stop
            # boundary; they do not grant another try of old-manual.
            wire.epoch = wire.stop_revision = 2
            await command("choose-gpt-6.1", op="control", operation="provider.select",
                          arguments={**target, "expectedConnectionKey": "same-test-account"})
            assert case.controls.selection == target and case.controls.selection_revision
            counts = len(wire.counts)
            compactions = len(wire.compactions)
            completions = len(wire.completions)
            wire.reducing_models.add(target["model"])
            terminal = await send("fresh-selected-model", "CHECK-FRESH-READ-ONLY: continue with GPT 6.1.")

            assert terminal["type"] == "generation.finished", terminal
            assert terminal["input_ids"] == ["fresh-selected-model"]
            assert worker.context_bindings["fresh-selected-model"]["interruptionRevision"] == 2
            assert wire.epoch == wire.stop_revision == 2
            assert len(wire.completions) == completions + 1
            assert wire.completions[-1]["model"] == target["model"]
            assert all(body["model"] == target["model"] for body, _ in wire.counts[counts:])
            assert all(body["model"] == target["model"] for body, _, _ in wire.compactions[compactions:])
            assert wire.effects == 1 and wire.unknown_invocations == 0
            after = await case.context.get_messages()
            assert after[:len(originals)] == originals
            assert sum(row.get("role") == "tool" and row.get("tool_call_id") == "effect-once"
                       for row in after) == 1
            retained = json.loads(case.adapter.recovery_path.read_bytes())
            assert retained["attempts"]["old-manual"] == legacy
            assert digest(retained["attempts"]["old-manual"]) == old_digest
            current = retained["attempts"][retained["current"]]
            assert current["kind"] == "model-transition" and current["state"] == "committed"
            assert current["foreground"]["inputId"] == "fresh-selected-model"
        finally:
            if not case.runtime.closed:
                await case.runtime.submit(Input("stop", activation=case.activation))
            # Preserve the original assertion if the old implementation's
            # expected generation failure also closes its execution task.
            await asyncio.gather(worker.execution, return_exceptions=True)


@pytest.mark.parametrize("origin, mounted_connection", [
    ("ui", "same-test-account"), ("user", "same-test-account"),
    ("agent", "same-test-account"), (None, "same-test-account"), ("ui", "changed-account")])
async def test_cold_human_edit_uses_saved_choice_without_replaying_manual_recovery(
        tmp_path, monkeypatch, origin, mounted_connection):
    from amplifier_web.automatic_history import display_message
    from amplifier_web.history_revision import receipt_path
    from amplifier_web.host.storage import SessionStore
    from amplifier_web.session_store import context_digest

    home, directory = tmp_path / "home", tmp_path / "native"
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(home))
    store = SessionStore.for_app(home, tmp_path)
    source = {"instance": "openai", "model": "gpt-6.2-sol", "effort": "high"}
    target = {"instance": "openai", "model": "gpt-6.1-sol"}
    wire = RecoveryWire()
    wire.epoch = wire.stop_revision = 2
    catalog = {"connectionKeys": {"openai": "same-test-account"}}

    async with ordinary_recovery_case(directory, wire, selection=source,
            foundation_store=store, provider_config={"base_url": "https://offline.invalid/v1"}) as first:
        coordinator = first.session.coordinator
        coordinator.register_capability("web.provider_catalog", catalog)
        await coordinator.mount("providers", first.selected, name="openai")
        await first.session.execute("SEED-EFFECT: preserve ORBIT.")
        await append_recovery_evidence(first.context, ["source"])
        await first.session.execute("Establish the GPT 6.2 checkpoint.")
        await first.checkpoint()
        checkpoint = json.loads(first.adapter.path.read_bytes())
        assert checkpoint["summary"] and checkpoint["identity"]["model"] == source["model"]
        await append_recovery_evidence(first.context, [str(i) for i in range(10)])
        originals = copy.deepcopy(await first.context.get_messages())
        await first.context.add_message({"role": "user", "content": "Interrupted input to edit."})
        await first.checkpoint()
        before = copy.deepcopy(await first.context.get_messages())
        legacy = {"commandId": "old-manual", "state": "unknown",
            "code": "recovery_outcome_unknown", "interruptionRevision": 1,
            "targetBytes": 1_500_000,
            "contract": {"version": 1, "sha256": digest(first.controls.recovery_contract())},
            "identity": copy.deepcopy(checkpoint["identity"]),
            # The person's later edit replaces an input of this abandoned
            # attempt, while the accepted checkpoint's originals stay intact.
            "sourceRevision": {"messages": len(before), "sha256": digest(before)},
            "progress": copy.deepcopy(checkpoint), "completedParts": 9}
        first.adapter.recovery_path.write_text(json.dumps({"version": 1,
            "current": "old-manual", "attempts": {"old-manual": legacy}}))
        first.adapter._journal = None
        await coordinator.mount("providers", first.raw, name="openai")
        await first.controls.perform("provider.select", {
            **target, "expectedConnectionKey": "same-test-account"})
        saved_revision = first.controls.selection_revision
        # Retain the actual zero-call refusal that the later human edit must
        # rebind. This earlier admission is synthetic; the cold worker below
        # owns the real edit, new input, provider request and durable result.
        first.runtime.generation = {"id": "earlier-generation", "initial_input_id": "earlier-input",
                                    "input_ids": ["earlier-input"]}
        first.runtime.accepted = {"earlier-input": Input("user", "Interrupted input to edit.",
                                                       id="earlier-input", activation=first.activation)}
        coordinator.register_capability("web.context_transition.input", lambda: {
            "inputId": "earlier-input", "selectionRevision": saved_revision})
        async def refuse_preparation(**kwargs):
            raise RuntimeError("known preparation refusal before paid work")
        coordinator.register_capability("context.recovery.recover", refuse_preparation)
        with pytest.raises(RuntimeError, match="known preparation refusal"):
            await first.adapter.run_pending(provider=first.raw, count_view=None)
        refused = copy.deepcopy(first.adapter._recovery_record())
        assert refused["state"] == "refused" and refused["calls"] == []
        assert refused["sourceRevision"] == {"messages": len(before), "sha256": digest(before)}
        first.runtime.generation = None

    # A new worker restores the already saved GPT 6.1 choice. There is no new
    # selection action, copied foreground capability, or old input replay.
    publications = []
    monkeypatch.setattr("amplifier_web.runtime_worker.publish", publications.append)
    async with ordinary_recovery_case(directory, wire, before, live=True, selection=target,
            foundation_store=store, provider_config={"base_url": "https://offline.invalid/v1"}) as case:
        coordinator = case.session.coordinator
        coordinator.register_capability("web.provider_catalog", catalog)
        coordinator.register_capability("live.checkpoint", case.checkpoint)
        await case.controls.restore()
        assert case.controls.selection == target
        assert case.controls.selection_revision == saved_revision
        assert case.controls.selection_binding == "same-test-account"
        worker = Worker()
        worker.session, worker.runtime, worker.controls = case.session, case.runtime, case.controls
        worker.activation_gate, worker.activation = case.gate, case.activation
        worker.shared_handle = SimpleNamespace(owner=None)
        worker.start_config = {"interruptionRevision": 2}
        case.runtime.capture_activation = case.gate.current
        case.runtime.observer = worker.observe
        coordinator.register_capability("web.context_transition.input", worker.transition_input)
        worker.capture_manager_failures()
        token = case.gate.bind(case.activation)
        try:
            worker.execution = asyncio.create_task(case.session.execute(""))
        finally:
            case.gate.reset(token)
        try:
            sid = case.session.session_id
            rows = store.load(sid)[0]
            source_view = {"id": sid, "nativeIdentity": sid, "runtimeSessionId": sid,
                "workspace": str(tmp_path), "status": "idle", "selection": target,
                "historyEditContextDigest": context_digest(rows)}
            source_view["messages"] = [value for index, row in enumerate(rows)
                if (value := display_message(row, index, source_view)) is not None]
            edited = source_view["messages"][-1]
            assert edited["text"] == "Interrupted input to edit."
            wire.reducing_models.add(target["model"])
            completed_before = len(wire.completions)
            coordinator.register_capability("web.provider_catalog", {
                "connectionKeys": {"openai": mounted_connection}})
            await worker.command({"op": "control", "id": "edit-command", "operation": "history.edit",
                "interruptionRevision": 2, "arguments": {"source": source_view,
                    "messageId": edited["id"], "operationId": "fresh-edit", "inputOrigin": origin,
                    "text": "CHECK-FRESH-READ-ONLY: resume; you were interrupted.", "attachments": []}})
            reply = next(row for row in publications if row.get("op") == "reply" and row.get("id") == "edit-command")
            if mounted_connection != "same-test-account":
                assert "mounted connection differs" in reply["error"]
                assert "fresh-edit" not in case.runtime.accepted
                assert len(wire.completions) == completed_before
                assert not receipt_path(home, sid, "fresh-edit").exists()
                assert store.load(sid)[0] == rows
                assert json.loads(case.adapter.recovery_path.read_bytes())["attempts"]["old-manual"] == legacy
                return
            assert "error" not in reply, reply
            terminal = await case.runtime.wait_for(lambda event:
                event["type"] in {"generation.finished", "generation.failed"}
                and "fresh-edit" in event.get("input_ids", []), timeout=10)
            if terminal["type"] == "generation.failed":
                await asyncio.gather(worker.execution, return_exceptions=True)
            failures = worker.execution_failure[2]["exceptionChain"] if worker.execution_failure else []
            if origin not in {"ui", "user"}:
                assert terminal["type"] == "generation.failed"
                assert any(row.get("contextRecoveryCode") == "transition_intent_required" for row in failures)
                assert len(wire.completions) == completed_before
                assert json.loads(case.adapter.recovery_path.read_bytes())["attempts"]["old-manual"] == legacy
                assert worker.context_bindings["fresh-edit"]["operation"] == "control"
                return
            assert terminal["type"] == "generation.finished", [
                row.get("contextRecoveryCode", row["errorType"]) for row in failures]
            assert terminal["input_ids"] == ["fresh-edit"]
            assert any(row.get("type") == "generation.started" and row.get("initial_input_id") == "fresh-edit"
                       for row in publications)
            assert case.runtime.accepted["fresh-edit"].kind == "user"
            assert case.controls.selection_revision == saved_revision
            assert wire.epoch == wire.stop_revision == 2
            assert len(wire.completions) == completed_before + 1
            assert wire.completions[-1]["model"] == target["model"]
            assert wire.effects == 1 and wire.unknown_invocations == 0
            retained = json.loads(case.adapter.recovery_path.read_bytes())
            assert retained["attempts"]["old-manual"] == legacy
            current = retained["attempts"][retained["current"]]
            assert current["kind"] == "model-transition" and current["state"] == "committed"
            assert current["foreground"]["inputId"] == "fresh-edit"
            assert current["commandId"] == refused["commandId"]
            assert current["maxCalls"] == refused["maxCalls"]
            assert current["preparations"][-1]["sourceRevision"] == refused["sourceRevision"]
            assert (await case.context.get_messages())[:len(originals)] == originals
            edit_receipt = json.loads(receipt_path(home, sid, "fresh-edit").read_text())
            assert edit_receipt["phase"] == "committed"
        finally:
            if not case.runtime.closed:
                await case.runtime.submit(Input("stop", activation=case.activation))
            await asyncio.gather(worker.execution, return_exceptions=True)
