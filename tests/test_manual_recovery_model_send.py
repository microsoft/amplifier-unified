"""Ordinary worker admission after a retained, unknown manual recovery.

The maintained native fixture supplies ownership and offline HTTP. Selection,
Send admission, the live loop, Context, and provider request construction are
real. This does not qualify a browser, live account, or provider service.
"""
import asyncio
import copy
import json
from types import SimpleNamespace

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
