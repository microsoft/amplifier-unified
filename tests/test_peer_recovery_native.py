"""A Full-access peer wakes a held chat in a real native session.

Only the provider and process transport are scripted. This is not subprocess,
restart or real-model evidence.
"""
import asyncio
import copy
import importlib.util
from pathlib import Path

import pytest

pytest.importorskip("amplifier_module_loop_live.orchestrator", reason="Needs the native live orchestrator")
pytest.importorskip("amplifier_module_context_simple", reason="Needs the native context module")

from fixtures.collaboration_native_probe import (
    DirectNativeHost,
    ScriptedProvider,
    peer_envelopes,
)
from test_access_mode import save as access

from amplifier_web import runtime_worker
from amplifier_web.service import AppService

HUMAN_INPUT, WAKE = "recovery-human", "recovery-wake"


class Recipient(ScriptedProvider):
    async def complete(self, request, **kwargs):
        self.calls += 1
        assert self.calls == 1, "The held objective must not continue on its own"
        envelope, _ = peer_envelopes(request)[-1]
        assert envelope["inputId"] == WAKE and "humanResume" not in envelope
        return self.final("Woken after the restart.")


@pytest.mark.parametrize("hold", ["pause", "block"])
async def test_native_full_peer_wakes_a_stopped_held_chat_once(tmp_path, monkeypatch, hold):
    host = DirectNativeHost()
    monkeypatch.setattr(runtime_worker, "publish", host.publish)
    monkeypatch.setenv("AMPLIFIER_HOME", str(tmp_path / "native"))
    monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(tmp_path / "app"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    app = host.app = AppService(tmp_path / "app", host, workspace=workspace)
    source, target = [app._new_session({"title": title}) for title in ("Sender", "Held root")]
    app.state["sessions"], app.state["selectedSessionId"] = [source, target], source["id"]
    app._publish()
    host.workers = {}
    await access(app, source)
    await access(app, target)
    paths = {name: Path(importlib.util.find_spec("amplifier_module_" + name.replace("-", "_")).origin).parent
             for name in ("loop-live", "context-simple")}
    recipient = Recipient()
    host.pump = asyncio.create_task(host.route_events())
    try:
        async with asyncio.timeout(60):
            worker = await host.mount(target, recipient, paths)
            await worker.controls.perform("task.create", {
                "commandId": "held-create", "origin": "agent", "expectedRevision": 0,
                "objective": "Finish the interrupted work", "maxTurns": 4,
            })
            target["task"] = copy.deepcopy((await worker.controls.perform(f"task.{hold}", {
                "commandId": "held-hold", "origin": "agent", "expectedRevision": 1,
                **({"reason": "Waiting"} if hold == "block" else {}),
            }))["task"])
            target.update(status="stopped", interruptionRevision=1)
            app._publish()
            status = worker.controls.tasks.record()["status"]
            await app.on_runtime_event("runtime.generation", {
                "sessionId": source["id"], "rootSessionId": source["id"],
                "event": "generation.started", "generation_id": "sender-generation"})
            await app.on_runtime_event("runtime.status", {
                "sessionId": source["id"], "status": "working",
                "event": "input.delivered", "inputId": HUMAN_INPUT})
            await app.app_bridge("dispatch", {
                "action": "coordination.followup", "id": WAKE,
                "args": {"sessionId": target["id"], "text": "Continue after the restart.", "mode": "auto"},
                "_runtimeSessionId": source["id"], "_generationId": "sender-generation",
                "_inputBindings": [{"inputId": HUMAN_INPUT, "clientId": None}],
            }, source["id"])
            await host.outcome(worker, WAKE)
            receipt = app.collaboration.receipt(WAKE)
            assert receipt["delivery"] == "accepted", receipt
            assert worker.controls.tasks.record()["status"] == status
            assert target["status"] not in {"stopped", "interrupted", "error"}, target["status"]
            assert recipient.calls == 1 and not host.errors and not host.approvals
    finally:
        await app.close()
