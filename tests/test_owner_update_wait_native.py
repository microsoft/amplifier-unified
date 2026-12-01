"""Native host for offline tests through AppService, Worker, Core/live + streaming.

`OwnerUpdateHost` gives a test the real worker, its activation, its shared
store handle and its checkpoint, with a scripted provider. DirectNativeHost's
serial transport is not full worker-process/restart qualification.

The update-wait cases that lived here drove the goal yield and the generated
continuation turn, which 0.140.0 replaced with the agent's own pause and
resume. tests/test_execution_suspension.py holds the native cases now.
"""
import asyncio

import pytest

pytest.importorskip("amplifier_module_loop_live.orchestrator")
pytest.importorskip("amplifier_module_loop_streaming")
pytest.importorskip("amplifier_module_context_simple")
shared = pytest.importorskip("amplifier_foundation.session.shared_state")

from fixtures.collaboration_native_probe import DirectNativeHost, PUBLISH_ROOT
from test_goal_peer_continuation import OrderingHost
from amplifier_web.handoff_boundary import inspect as inspect_boundary
from amplifier_foundation.session.activation import ActivationGate
from amplifier_module_loop_live.runtime import Input


class OwnerUpdateHost(OrderingHost):
    def __init__(self):
        super().__init__()
        self.workers = {}
        self.failures = []
        self.failed = asyncio.Event()

    async def mount(self, row, provider, paths):
        # Unlike OrderingHost's post-mount gate, this test needs activation
        # installed BEFORE execute captures its writer-lifetime context.
        return await DirectNativeHost.mount(self, row, provider, paths)

    async def before_execute(self, worker):
        sid = worker.runtime.session_id
        # RuntimeManager owns this identity independently of shared-store
        # acquisitions. The idle writer retains the same process.
        owner = self.workers[sid] = {"runtimeOwnerId": "native-probe-owner:" + sid}
        transport = worker.bridge

        async def owned_bridge(operation, args):
            try:
                assert self.workers.get(sid) is owner, "Native transport owner changed"
                # Stamp at transport, after Worker.app_access_bridge has stamped
                # the real native generation and stripped model-supplied fields.
                return await transport(operation, {
                    **args, "_runtimeOwnerId": owner["runtimeOwnerId"],
                })
            except Exception as exc:
                self.fail("bridge " + operation, exc)
                raise

        worker.bridge = owned_bridge
        worker.activation_gate = ActivationGate()
        worker.activation = worker.activation_gate.activate()
        worker.runtime.capture_activation = worker.activation_gate.current
        coordinator = worker.session.coordinator
        coordinator.register_capability("live.activation", worker.activation_gate)
        worker.shared_store = shared.SharedSessionStore(
            worker.workspace, worker.runtime.session_id, root=self.app.data_dir / "shared")
        worker.shared_store_stamp = shared.file_stamp
        worker.shared_handle = worker.shared_store.acquire(app="amplifier-unified", fixture=True)
        # Same controls-before-transcript contract as the production checkpoint.
        checkpoint = coordinator.get_capability("live.checkpoint")

        async def retained_checkpoint(*args, **kwargs):
            worker.controls.persist(task_only=True)
            return await checkpoint(*args, **kwargs)

        coordinator.register_capability("live.checkpoint", retained_checkpoint)

    async def send(self, session, text, input_id, emit):
        worker = self.roots[session["id"]]
        try:
            async with worker.command_lock:
                worker.controls.require_idle()
                worker.context_bindings[input_id] = session.get("surfaceInputs", {}).get(input_id, {})
                token = worker.activation_gate.bind(worker.activation)
                try:
                    # Match Worker.handle(send): do not depend on the service
                    # task inheriting the mount coroutine's ContextVar token.
                    identity = await worker.runtime.submit(Input(
                        "user", text, id=input_id, activation=worker.activation))
                finally:
                    worker.activation_gate.reset(token)
            return {"accepted": True, "inputId": identity, "completed": False}
        except Exception as exc:
            self.fail("native send " + input_id, exc)
            raise

    async def control(self, sid, operation, args, *, guard=None):
        worker = self.roots[sid]
        async with worker.command_lock:
            if guard:
                guard()
            return await worker.controls.perform(operation, args)

    async def handoff_boundary(self, sid, boundary_id, cancel=False, *, update=False, receipt=None):
        expected = (receipt or {}).get("updateWait")
        if expected and self.workers[sid]["runtimeOwnerId"] != expected["owner"]:
            raise ValueError("The requesting runtime owner changed before its update boundary.")
        return await inspect_boundary(
            self.roots[sid], boundary_id, cancel, update=update, expected=expected)

    def fail(self, stage, error):
        self.failures.append(f"{stage}: {type(error).__name__}: {error}")
        self.failed.set()

    def publish(self, event):
        super().publish(event)
        if event.get("type") in {"generation.failed", "generation.detached", "session.failed", "runtime.error"}:
            self.fail("native event", RuntimeError(repr(event)))

    def diagnostic(self, worker, stage):
        events = [{key: event[key] for key in (
            "type", "sequence", "input_id", "input_ids", "generation_id",
            "error", "error_type", "error_category", "error_stage",
        ) if key in event} for event in worker.runtime.events[-8:]]
        source = self.app._session(worker.runtime.session_id)
        return (f"{stage}; failures={self.failures!r}; routing={self.errors!r}; "
                f"nativeEvents={events!r}; generation={worker.runtime.generation!r}; "
                f"hostStatus={source.get('status')!r}; "
                f"delivery={[(m.get('inputId'), m.get('delivery')) for m in source['messages'] if m.get('role') == 'user']!r}")

    async def wait_stage(self, worker, awaitable, stage, timeout=10):
        """Race positive evidence against real execution/transport failure."""
        observed = asyncio.ensure_future(awaitable)
        failed = asyncio.create_task(self.failed.wait())
        try:
            done, _ = await asyncio.wait(
                {observed, failed, worker.execution}, timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED)
            if self.failed.is_set():
                raise AssertionError(self.diagnostic(worker, stage))
            if worker.execution in done:
                try:
                    worker.execution.result()
                except BaseException as exc:
                    raise AssertionError(self.diagnostic(worker, stage)) from exc
                raise AssertionError("Native execution exited before " + self.diagnostic(worker, stage))
            if observed not in done:
                raise AssertionError("Timed out awaiting " + self.diagnostic(worker, stage))
            try:
                return observed.result()
            except Exception as exc:
                raise AssertionError(self.diagnostic(worker, stage)) from exc
        finally:
            # Never cancel/retry the worker just to end an observation.
            for task in (observed, failed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(observed, failed, return_exceptions=True)

    async def settle(self):
        async with asyncio.timeout(5):
            while True:
                await self.flush()
                tasks = list(self.app.tasks)
                if not tasks:
                    return
                results = await asyncio.gather(*tasks, return_exceptions=True)
                for task, result in zip(tasks, results):
                    # Publication coalescing cancels its old flush task normally.
                    # Do not swallow cancellation/failure of domain work.
                    if task.cancelled() and task.get_coro().__name__ == "_flush_progress":
                        continue
                    if isinstance(result, BaseException):
                        raise AssertionError(f"Service settlement failed: {result!r}") from result

    async def checkpoint_and_park(self, worker):
        token = PUBLISH_ROOT.set(worker.runtime.session_id)
        try:
            assert await worker.checkpoint_idle()
        finally:
            PUBLISH_ROOT.reset(token)
        await self.flush()
        assert worker.idle() and worker.shared_handle.active

    async def automatic_input(self, session, args, guard, steering):
        worker = self.roots[session["id"]]
        root = PUBLISH_ROOT.set(session["id"])
        try:
            token = worker.activation_gate.bind(worker.activation)
            try:
                return await super().automatic_input(session, args, guard, steering)
            finally:
                worker.activation_gate.reset(token)
        finally:
            PUBLISH_ROOT.reset(root)

    async def close(self):
        try:
            await super().close()
        finally:
            for worker in self.roots.values():
                if worker.shared_handle:
                    worker.shared_handle.release()
                    worker.shared_handle = None
