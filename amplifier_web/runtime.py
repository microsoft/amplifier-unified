"""Process-isolated, configured Amplifier sessions and their public event bridge.

The web server never changes cwd or imports provider SDKs. Each worker owns the
app-owned Foundation lifecycle and standalone Amplifier configuration.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import copy
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time
import uuid
from typing import Any, Awaitable, Callable

from .conversation_participants import native_execution_id
from .runtime_protocol import INPUT_CONTROLS, MAX_MESSAGE_BYTES, encode_message
from .update_drain import UpdateDeferred
from .performance_diagnostics import measure, measured

FILE_ACCESS_REFRESH_TIMEOUT = 10
_CURRENT_GENERATION = object()
_LOG = logging.getLogger(__name__)
_WINDOWS = os.name == 'nt'
_WINDOWS_STOP_SECONDS = 15.0
_CURRENT_INPUT_ADMISSION: ContextVar[tuple[Any, str, object] | None] = ContextVar(
    'amplifier_web_current_input_admission', default=None
)


@dataclass
class _WorkerProcessObservation:
    """Read-only-to-consumers lifecycle facts, not an asyncio Process facade.

    Existing host readers use only pid/returncode. On Windows pid remains unset
    until the worker handshake verifies it, never the guard/uv/redirector PID.
    A non-None returncode means the entire owned job
    and I/O have settled; 'unknown' explicitly preserves an unreported exit code.
    Signalling, waiting and streams belong to the separately retained job owner.
    """
    pid: int | None = None
    returncode: int | str | None = None


class _WindowsWorkerOwner:
    def __init__(self, job):
        self.job = job
        self.process = _WorkerProcessObservation()
        self.stdout = _BoundedWorkerLines(job.stdout)
        self.result = None
        self.completion = asyncio.create_task(self._observe())
        self.completion.add_done_callback(lambda task: None if task.cancelled() else task.exception())

    async def _observe(self):
        self.result = await self.job.wait()
        self._record(self.result)
        return self.result

    def _record(self, result):
        if result.active_processes != 0 or not self.job.tree_empty or not self.job.io_finalized:
            raise RuntimeError('Windows worker cleanup is unconfirmed; ownership retained')
        self.result = result
        self.process.returncode = (result.payload_returncode
                                   if result.payload_returncode is not None else 'unknown')

    async def wait(self):
        await asyncio.shield(self.completion)
        return self.process.returncode

    async def identify(self, timeout):
        line = await asyncio.wait_for(self.stdout.readline(), timeout)
        identity = json.loads(line)
        if (not isinstance(identity, dict)
                or set(identity) != {'type', 'pid', 'created'}
                or identity['type'] != 'runtime.identity'):
            raise RuntimeError('Windows worker identity handshake is missing')
        if identity['pid'] == self.job.identity.guard_pid:
            raise RuntimeError('Windows guard cannot identify as the conversation worker')
        self.job.verify_member(identity['pid'], identity['created'])
        self.process.pid = identity['pid']
        self.created = identity['created']

    async def close(self):
        self._record(await self.job.close())
        # A forced close can settle before the monitor's next poll.
        await asyncio.shield(self.completion)


class _BoundedWorkerLines:
    """Protocol lines independent of the job primitive's 64 KiB pipe watermark."""
    def __init__(self, stream, limit=MAX_MESSAGE_BYTES):
        self.stream, self.limit, self.buffer = stream, limit, bytearray()

    async def readline(self):
        start = 0
        while True:
            end = self.buffer.find(b'\n', start)
            if end >= 0:
                line = bytes(self.buffer[:end + 1])
                del self.buffer[:end + 1]
                return line
            if len(self.buffer) >= self.limit:
                raise ValueError('Runtime message exceeds the transport limit')
            start = len(self.buffer)
            chunk = await self.stream.read(min(64 * 1024, self.limit - len(self.buffer)))
            if not chunk:
                line = bytes(self.buffer)
                self.buffer.clear()
                return line
            self.buffer.extend(chunk)


def _worker_pipes(row):
    owner = row.get('windows_owner')
    return owner.job if owner is not None else row['process']


async def _wait_worker(row):
    owner = row.get('windows_owner')
    return await (owner.wait() if owner is not None else row['process'].wait())

Emitter = Callable[[str, dict], Awaitable[None]]

class RuntimeOperationPending(RuntimeError):
    """A written operation has no reply yet; its outcome remains uncertain."""

    def __init__(self, operation):
        self.operation = operation
        super().__init__('The runtime operation has not returned yet. It may still be running; do not automatically repeat it.')


class RuntimeStartupError(RuntimeError):
    """This attempt failed preparation before the worker submitted its input."""


class RuntimePreparationStopped(RuntimeStartupError):
    """Explicit user Stop interrupted preparation before native input admission.

    Distinct from ``RuntimePreparationCancelled(asyncio.CancelledError)``, which
    represents an external cancellation of the caller task itself.
    """


def _preparation_stop_error(preparation, default_message):
    if preparation.get('shutdown'):
        return RuntimeHostClosingError()
    if preparation.get('stop_reason') == 'stopped':
        return RuntimePreparationStopped('Preparation was stopped before your message was sent.')
    return RuntimeStartupError(default_message)


_PREVIOUS_SETTINGS_IN_USE = "This chat's worker is still using its previous settings. Retry your message when the worker is free."


class QueuedTurnDeferred(RuntimeStartupError):
    """A new run won admission; this waiting input has had no effects."""


class RuntimeHostClosingError(RuntimeError):
    """The host deliberately closed admission; outstanding effects stay unknown."""

    def __init__(self):
        super().__init__('The runtime host is closing. Unconfirmed work was not replayed.')


class RuntimePreparationCancelled(asyncio.CancelledError):
    """The outer task was cancelled before native input admission."""


async def _terminate_worker_process(proc, *, timeout=5):
    """Terminate the worker's owned process group and reap its root process."""
    if proc.returncode is not None:
        return
    try:
        if os.name != 'nt':
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout)
    except TimeoutError:
        try:
            if os.name != 'nt':
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        await proc.wait()
    if proc.returncode is None:
        raise RuntimeError('Worker process cleanup is unconfirmed; ownership retained')


async def _terminate_unregistered(proc, windows_owner=None):
    """Reap a spawned preparation process before releasing its cleanup owner."""
    async def stop():
        if windows_owner is not None:
            await windows_owner.close()
        else:
            await _terminate_worker_process(proc, timeout=2)
    task = asyncio.create_task(stop())
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


class SessionInUseError(RuntimeError):
    """A definite rejected admission, not an uncertain execution failure."""

    def __init__(self, owner=None):
        self.owner = owner if isinstance(owner, dict) else {}
        from .session_ownership import owner_label
        super().__init__(
            f"This conversation is in use by {owner_label(self.owner)}. "
            "Use the conversation's Continue here action. Your draft has been kept."
        )


class HandoffNotStartedError(SessionInUseError):
    """The initial writer check refused handoff before any release effect."""


def _worker_error(data):
    if data.get("code") == "session_busy":
        return SessionInUseError(data.get("owner"))
    if data.get("code") == "read_only_unavailable":
        from .side_chat_profile import ReadOnlyUnavailable
        error = RuntimeStartupError(str(ReadOnlyUnavailable()))
        error.code = "read_only_unavailable"
        return error
    if data.get("code") == "module_load_failed":
        from .module_failures import ConfiguredModuleError
        return ConfiguredModuleError(data.get("moduleFailures", []))
    if data.get("code") == "worker_preparation_failed":
        from .module_failures import ConfiguredModuleError
        from .worker_diagnostics import receipt_path
        error = RuntimeStartupError('The conversation worker could not start. This attempt did not send your message.')
        from .session_health import failure_details
        detail = failure_details(data.get('error', ''))
        if detail['category'] == 'provider_selection':
            error.args = (f"ProviderSelectionError: {detail['summary']} {detail['guidance']}",)
        elif detail['category'] == 'bundle_configuration':
            error.args = (f"{detail['errorType']}: {detail['summary']} {detail['guidance']}",)
        error.failures = ConfiguredModuleError(data.get('moduleFailures', [])).failures
        if error.failures:
            error.args = (str(error) + '\n\n' + str(ConfiguredModuleError(error.failures)),)
        diagnostic = receipt_path(data.get('diagnosticReceipt'))
        if diagnostic:
            error.diagnostic_path = diagnostic
        return error
    return RuntimeError(data.get("error", "Amplifier runtime failed"))


def normalize_event(event: dict, session_id: str, input_id: str | None = None):
    """Only publish useful runtime events; keep analysis/provider payloads private."""
    kind = event.get("type", "")
    base = {"sessionId": session_id}
    if kind == 'runtime.error' and 'terminalFailure' in event:
        from .support_diagnostics import terminal_exception_capture
        capture = terminal_exception_capture(event['terminalFailure'])
        return ('runtime.error', {**base, 'terminalFailure': capture,
                'error': 'The manager turn failed. Work was not replayed.'}) if capture else None
    if kind == 'runtime.bridge':
        from .support_diagnostics import event_detail
        return kind, {**base, **event_detail(event)}
    if kind == 'runtime.timing':
        from .performance_diagnostics import timing_metadata
        return kind, {**base, 'timing': timing_metadata(event.get('timing'))}
    if kind == 'image.generated':
        return kind, {**base, 'nodeId': event.get('nodeId'), 'receipt': event.get('receipt')}
    if kind == 'runtime.ownership':
        return kind, {**base, **{key: event[key] for key in ('status', 'source', 'detail') if key in event}}
    if kind in {'session.naming','session.naming.progress'}:
        return kind, {**base,**{key:event[key] for key in ('name','description','completedInputs','nameRevision') if key in event}}
    if kind == 'session.naming.finished':
        return kind, base
    if kind == "execution.event":
        event = event.get("event", {})
        allowed = ("id", "revision", "producerId", "budgetRevision", "admittedAt", "parentId", "turnId", "admissionInputId", "generationId", "purpose", "sessionId", "rootSessionId", "kind", "phase", "label",
            "toolCallId", "provider", "model", "parentProvider", "routing", "runId", "startedAt", "endedAt", "usage", "summary", "input", "output", "error", "lifecycle", "failure", "liveObservation")
        public = {key:event[key] for key in allowed if key in event and (key not in {"input", "output", "error"} or event.get("kind") == "tool")}
        if event.get('kind') == 'llm' and 'modelOutcome' in event:
            from .model_outcome import public_outcome
            public.update(public_outcome(event['modelOutcome']))
        if (event.get('kind') == 'llm' and not event.get('purpose') and
                event.get('sessionId') == event.get('rootSessionId') == session_id):
            if event.get('phase') == 'running' and 'turnModelSettings' in event:
                from .turn_model_settings import public_receipt
                public['turnModelSettings'] = public_receipt(event['turnModelSettings'], public.get('model'))
            if event.get('phase') == 'completed' and isinstance(event.get('promptCostBasis'), dict):
                from .next_message_impact import observation
                seen = observation(event)
                public['promptCostBasis'] = {k: seen[k] for k in ('instance','traits','portableHistoryTokens','modelWindow') if k in seen}
            if event.get('phase') == 'error':
                failure_info = event.get('failure') if isinstance(event.get('failure'), dict) else {}
                if (failure_info.get('category') == 'context_limit'
                        or event.get('errorCode') == 'context_limit'
                        or event.get('errorType') == 'ContextLengthError'):
                    if not isinstance(public.get('failure'), dict):
                        public['failure'] = {'category': 'context_limit'}
                    rejected = event.get('rejectedInputTokens')
                    if type(rejected) is int and rejected > 0:
                        public['rejectedInputTokens'] = rejected
                    basis = event.get('promptCostBasis')
                    if isinstance(basis, dict):
                        bounded = {}
                        inst = basis.get('instance')
                        if isinstance(inst, str) and 0 < len(inst) <= 160:
                            bounded['instance'] = inst
                        win = basis.get('modelWindow')
                        if type(win) is int and win > 0:
                            bounded['modelWindow'] = win
                        if bounded:
                            public['promptCostBasis'] = bounded
        if event.get("phase") == "running" and event.get("incompleteHistoryDispatched") is True:
            public["incompleteHistoryDispatched"] = True
        from .tool_observations import metadata as tool_metadata
        public.update(tool_metadata(event))
        if event.get('kind') == 'tool' and event.get('label') == 'todo' and 'statusPlan' in event:
            from .status_protocol.hook import accepted_plan
            public['statusPlan'] = accepted_plan({'todos': event['statusPlan']})
        if (event.get('kind') == 'tool' and event.get('label') == 'todo'
                and event.get('phase') == 'completed' and 'reportedPlan' in event
                and event.get('sessionId') == event.get('rootSessionId') == session_id):
            from .chat_plan import accepted_report
            reported = accepted_report({'todos': event['reportedPlan']})
            if reported is not None:
                public['reportedPlan'] = reported
        if event.get('kind') == 'tool' and event.get('label') in {'image_generate', 'nano-banana'}:
            from .image_generation import metadata
            image = metadata(event.get('imageGeneration'))
            if image:
                public['imageGeneration'] = image
        if "routing" in public:
            from .host.model_selection import public_routing
            public["routing"] = public_routing(public["routing"])
        return "execution.event", public
    if kind == "runtime.activity":
        allowed = {"model", "processing", "waiting-workers", "tools", "retrying", "compacting"}
        phase = event.get("phase")
        if phase not in allowed:
            return None
        return "runtime.status", {**base, "status": "working", "activityOnly": True, "phase": phase,
            "detail": event.get("detail", "Working"), "activeWorkers": event.get("activeWorkers", 0),
            **{key:event[key] for key in ("retryAttempt", "retryMax") if key in event}}
    if kind == "assistant.delta":
        return "assistant.delta", {**base, "text": event.get("text", ""),
            "inputId": (event.get("input_ids") or [input_id])[-1],
            "generationId": event.get("generation_id"), "inputIds": event.get("input_ids", []),
            "requestId": event.get("request_id"), "blockIndex": event.get("block_index")}
    if kind == "assistant.message":
        from .assistant_messages import metadata
        return "assistant.message", {**base, "text": event.get("text", ""),
            "inputId": (event.get("input_ids") or [input_id])[-1],
            "generationId": event.get("generation_id"), "inputIds": event.get("input_ids", []),
            **metadata(event),
            **{key: event[key] for key in ("scheduled_monitor_input_id", "scheduled_monitor_only", "observation_input_id", "observation_id") if key in event}}
    if kind in {"generation.started", "generation.finished", "generation.failed", "generation.detached"}:
        if 'observedAt' in event:
            base['observedAt'] = event.get('observedAt')
        identity = event.get("sessionId") or event.get("session_id") or session_id
        root = event.get("rootSessionId") or event.get("root_session_id") or session_id
        return "runtime.generation", {**base, "sessionId": identity, "rootSessionId": root, "event": kind,
            **{key: event[key] for key in ("generation_id", "input_ids", "initial_input_id", "interruptionRevision",
                "text", "nativeTerminal", "finalMessageRefs", "active_job_ids", "disposition", "error_type", "error_category", "error_code", "error_stage", "count_failure", "retryable", "accepted_input_ids", "scheduled_monitor_input_id", "scheduled_monitor_only", "observation_input_id", "observation_id", "goal_run") if key in event}}
    if kind == "collaboration.checkpoint":
        return "runtime.collaboration_checkpoint", {**base,
            "generation_id": event.get("generation_id"), "messageAnchors": event.get("messageAnchors", []),
            "sessionId": event.get("sessionId") or event.get("session_id") or session_id,
            "rootSessionId": event.get("rootSessionId") or event.get("root_session_id") or session_id}
    if kind in {"steering.sent", "steering.accepted", "steering.applied", "steering.pending", "steering.failed", "steering.held", "steering.unknown", "native.outcome_unknown"}:
        return "runtime.steering", {**base, "event": kind, **{key: event[key] for key in
            ("input_id", "response_id", "steer_id", "accepted", "reason", "execution_replayed",
             "target_generation_id", "disposition", "generation_id", "delivery", "interruptionRevision") if key in event}}
    if kind in {"input.queued", "input.held", "input.unknown"} and event.get('delivery') in {'request_boundary', 'native'}:
        return "runtime.steering", {**base, "event": kind, **{key: event[key] for key in
            ("input_id", "generation_id", "target_generation_id", "delivery", "reason", "interruptionRevision") if key in event}}
    if kind.startswith("job."):
        statuses = {"queued": "queued", "returned": "completed", "failed": "error",
                    "cancelled": "cancelled", "cancel_requested": "stopping", "recovered": "interrupted",
                    "paused": "paused"}
        return "worker.updated", {**base, "id": event.get("job_id"),
            "status": (statuses.get(event.get("status"), event.get("status")) or "interrupted") if kind == "job.recovered" else statuses.get(kind[4:]) or event.get("status") or "running",
            "callId": event.get("call_id"), "name": event.get("agent") or "Delegated work",
            "kind": "job", "event": kind, "updatedAt": event.get("time"),
            **({"tool": event["tool"]} if kind == "job.queued" and isinstance(event.get("tool"), str) else {})}
    if kind == "worker.activity":
        return "worker.updated", {**base, "id": event.get("workerId"), "activityOnly": True,
            "phase": event.get("phase"), "detail": event.get("detail"),
            "callId": event.get("callId"), "name": event.get("name", "Worker"),
            "kind": "session", "updatedAt": event.get("time"),
            **{key:event[key] for key in ("runId", "retryAttempt", "retryMax") if key in event}}
    if kind == "child.updated":
        from .host.model_selection import public_routing
        return "worker.updated", {**base, "id": event.get("sessionId"),
            "status": event.get("status", "running"), "name": event.get("agent", "Worker"),
            "report": event.get("report", ""), "persistent": event.get("persistent", False),
            "callId": event.get("callId"), "kind": "session", "updatedAt": event.get("time"),
            **({"routing": public_routing(event["routing"])} if "routing" in event else {}),
            **{key: event[key] for key in ("runId", "parentSessionId", "reportId", "reports", "reportTruncated", "reportSourceChars", "reportWindow", "event") if key in event}}
    if kind == "session.closed":
        # Native loop closure is availability evidence, not a human Stop.
        # The owning reader can add that fact only from its retained stop reason.
        return "runtime.warmth", {**base, "status": "cold"}
    if kind in {'session.pause_requested', 'session.suspended', 'session.resuming', 'session.execution_resumed'}:
        return 'runtime.suspension', {**base, 'event': kind,
            **{key: event[key] for key in ('epoch', 'generation_id', 'interruptionRevision') if key in event}}
    statuses = {"session.ready": "ready", "session.idle": "idle",
                "input.delivered": "working"}
    if kind in statuses:
        return "runtime.status", {**base, "status": statuses[kind], "event": kind,
            **({'executionSuspensionSupported': event['executionSuspensionSupported']}
               if kind == 'session.ready' and type(event.get('executionSuspensionSupported')) is bool else {}),
            **({"inputId": event["input_id"]} if "input_id" in event else {}),
            **({key: event[key] for key in ('input_id', 'generation_id', 'target_generation_id',
                'delivery', 'interruptionRevision', 'source', 'call_id') if key in event} if kind == 'input.delivered' else {})}
    if kind == 'command.rejected' and 'callback_kind' in event:
        from .support_diagnostics import callback_rejection_detail
        detail = callback_rejection_detail(event)
        return 'runtime.error', {**base, 'event': kind, 'errorType': None,
                                 'error': detail.get('reason', kind), **detail}
    if kind in {"provider.error", "persistence.failed", "command.rejected", "native.error"}:
        return "runtime.error", {**base, "error": event.get("reason") or event.get("error_type") or kind,
                                  "event": kind, "errorType": event.get("error_type")}
    if kind in {"tool.pre", "tool.post", "tool.error"}:
        return "runtime.tool", {**base, "tool": event.get("tool"), "callId": event.get("call_id"), "phase": kind[5:]}
    return None


class RuntimeManager:
    def __init__(self, app_bridge=None, *, command=None, startup_timeout=600,
                 preparation_timeout=3600, progress_interval=5, retention=None, performance_diagnostics=None):
        self.app_bridge = app_bridge
        self.performance_diagnostics = performance_diagnostics
        self.command = command
        self.startup_timeout = startup_timeout
        # Qualification has several independently bounded 900s install/probe
        # phases. Worker-ready time starts only after that preparation finishes.
        self.preparation_timeout = preparation_timeout
        self.progress_interval = progress_interval
        self.workers: dict[str, dict] = {}
        self._preparations: dict[str, dict] = {}
        self._input_admissions: dict[str, set[object]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._closed = False
        self._retired = {}
        self._consumer_runtime_lock = threading.Lock()
        self._ephemeral_mcp = {}  # Current trusted attachments only; never durable session configuration.
        self._execution_state = None
        self._configuration_revision = lambda: 0
        self._input_configuration = None
        self.boundary_reply_timeout = 1
        self.home = None
        from .runtime_retention import WorkerRetention
        self.retention = WorkerRetention(self, retention)

    async def bind_ephemeral_mcp(self, session_id, attachment_id, servers):
        """Bind one trusted attachment without starting or replacing execution."""
        # Copy only this attachment's descriptors; callers cannot mutate mounted
        # credentials later. No history/state snapshot or persisted config changes.
        if not isinstance(servers, dict):
            raise ValueError("Ephemeral MCP servers must be a mapping")
        servers = copy.deepcopy(servers)
        retiring = None
        while True:
            async with self._admission(session_id):
                prior = self._ephemeral_mcp.get(session_id)
                row = self.workers.get(session_id)
                if retiring is not None and (row is not None or prior is not None):
                    raise ValueError("MCP attachment owner changed or retirement was not confirmed; no binding was replaced")
                if row and row["process"].returncode is None:
                    if row.get("ephemeral_mcp_binding"):
                        if prior == (attachment_id, servers):
                            return
                        # Only a released attachment may retire its settled worker.
                        # The worker's own handshake also checks active child work.
                        if prior or not self.retention.eligible(row) or self.retention.protected(session_id):
                            raise ValueError("The existing worker still owns another MCP attachment; wait for its retirement before reattaching")
                        retiring = self.retention.schedule(session_id, row)
                    elif servers:
                        raise ValueError("MCP attachment requires a fresh native worker; existing work was not stopped")
                if retiring is None or row is None:
                    if prior and prior[0] != attachment_id:
                        raise ValueError("This native session already has an MCP attachment")
                    if servers:
                        self._ephemeral_mcp[session_id] = (attachment_id, servers)
                    else:
                        self._ephemeral_mcp.pop(session_id, None)
                    return
            # Keep retirement owned by the manager if this attachment goes away.
            # Recheck the binding and worker after the acknowledged handshake.
            await asyncio.wait_for(asyncio.shield(retiring), self.retention.reply_timeout)

    def release_ephemeral_mcp(self, session_id, attachment_id):
        """Release future use; an admitted worker owns cleanup of its live tools."""
        prior = self._ephemeral_mcp.get(session_id)
        if prior and prior[0] == attachment_id:
            self._ephemeral_mcp.pop(session_id)

    async def retire_attachment(self, session_id, attachment_id, *, guard):
        """Conditionally retire this attachment's exact native owner, never Stop.

        Keep its live tools until the worker acknowledges quiescence. A caller
        timeout or cancellation leaves reconciliation and the binding intact.
        """
        lock = self._locks.setdefault(session_id, asyncio.Lock())
        if lock.locked():
            return 'busy'
        async with lock:
            if self._closed or guard() or self.retention.is_protected(session_id):
                return 'busy'
            self._check_preparation_cleanup(session_id)
            binding = self._ephemeral_mcp.get(session_id)
            if binding and binding[0] != attachment_id:
                return 'busy'
            row = self.workers.get(session_id)
            if row is not None:
                if row.get('closing') or row.get('stop_task'):
                    return 'unknown'
                if not self.retention.due(session_id, row):
                    return 'busy'
                mounted = row.get('ephemeral_mcp_binding')
                if mounted and (not binding or mounted != attachment_id):
                    return 'busy'
                pending = self.retention.schedule(session_id, row)
            else:
                pending = None
        if pending is not None:
            try:
                result = await asyncio.wait_for(asyncio.shield(pending), self.retention.reply_timeout)
            except TimeoutError:
                return 'unknown'
            if result is not True:
                return 'busy' if result is False else 'unknown'
        async with lock:
            if (self._closed or guard() or self.retention.is_protected(session_id)
                    or self.workers.get(session_id) is not None
                    or self._ephemeral_mcp.get(session_id) != binding):
                return 'busy'
            if binding is not None:
                self._ephemeral_mcp.pop(session_id)
            return 'retired'

    async def retire_idle(self, session_id, owner_id, *, guard):
        """Retire an exact settled owner by the existing acknowledged handshake."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            if guard():
                return False
            row = self.workers.get(session_id)
            if (not row or row.get('runtimeOwnerId') != owner_id
                    or self.has_input_admission(session_id)
                    or not self.retention.eligible(row) or session_id in self._ephemeral_mcp):
                return False
            pending = self.retention.schedule(session_id, row)
        # A caller timeout/cancellation is not permission to cancel ownership
        # reconciliation or to treat the worker as absent.
        try:
            return await asyncio.wait_for(asyncio.shield(pending), self.retention.reply_timeout)
        except asyncio.CancelledError:
            if not self._closed and not asyncio.current_task().cancelling():
                return False  # Conversation Stop superseded this retirement.
            raise

    def _check_mcp_attachment(self, session_id, row):
        binding = row.get("ephemeral_mcp_binding")
        current = self._ephemeral_mcp.get(session_id)
        if binding and (current is None or current[0] != binding):
            raise RuntimeError("The worker's MCP attachment was released. Existing work may continue; new work requires its retirement and a fresh attachment.")

    def bind_execution_state(self, read):
        """Host-owned synchronous authority; never supplied by a model command."""
        self._execution_state = read

    def bind_configuration_revision(self, read):
        """Capture host configuration provenance before asynchronous preparation."""
        self._configuration_revision = read

    def bind_input_configuration(self, prepare):
        """Host-only next-message validation; never invoked by reads or warmup."""
        self._input_configuration = prepare

    def _check_execution(self, sid, session=None, *, allow_fenced=False):
        if self._execution_state is None:
            return
        current = self._execution_state(sid)
        if current.get('hostMatches') is False and not allow_fenced:
            raise ValueError('The saved execution host differs from this local host. Cross-host execution is unavailable.')
        if current['fenced'] and not allow_fenced:
            raise ValueError('The task execution handoff is pending or unconfirmed. Choose Check move in Task execution folder to read its saved facts without repeating work. An unconfirmed writer release still needs recovery by its original owner.')
        if session is not None and (
            session.get('executionRevision', 0) != current['revision']
            or (session.get('workingDirectory') or session.get('workspace')) != current['directory']
        ):
            raise ValueError('The task execution folder changed before runtime admission. Retry from the current task state; no input was replayed.')
        return current

    @contextmanager
    def _admitting_input(self, sid):
        token = object()
        tokens = self._input_admissions.setdefault(sid, set())
        tokens.add(token)
        try:
            owner = asyncio.current_task()
        except RuntimeError:
            owner = None
        reset = _CURRENT_INPUT_ADMISSION.set((owner, sid, token))
        try:
            yield
        finally:
            _CURRENT_INPUT_ADMISSION.reset(reset)
            tokens.discard(token)
            if not tokens:
                self._input_admissions.pop(sid, None)

    def has_input_admission(self, sid, *, exclude_current=False):
        """True while an input send, retry, or peer admission is in flight for this session."""
        tokens = self._input_admissions.get(sid)
        if not tokens:
            return False
        if exclude_current:
            current = _CURRENT_INPUT_ADMISSION.get()
            try:
                task = asyncio.current_task()
            except RuntimeError:
                task = None
            if current is not None and current[0] is task and current[1] == sid:
                return bool(tokens - {current[2]})
        return True

    def pending_session_ids(self):
        return sorted({sid for sid, lock in self._locks.items() if lock.locked()} | {
            sid for sid, row in self.workers.items()
            if row.get("inflight") and row["process"].returncode is None})

    def has_pending_operations(self):
        """Preparing a worker or waiting for its reply must defer host updates."""
        return any(lock.locked() for lock in self._locks.values()) or any(
            row.get("inflight") and row["process"].returncode is None
            for row in self.workers.values()
        )

    def promote_generation(self, generation, *, protected=None):
        """A host promotion changes future starts, never mounted code in place.

        Old workers remain leased until their own retire handshake proves
        there are no active jobs, approvals, queued inputs or uncertain effects.
        This boundary is usable by future host/agent protocol adapters as well.
        """
        self.retention.protected = protected or (lambda sid: False)
        configuration = self._configuration_revision()
        for sid, row in self.workers.items():
            channel_current = row.get('channel_runtime') and row.get('configurationRevision') == configuration
            row['update_pending'] = not channel_current and row.get('generation') != generation
        self.retention.wake()

    def generation_usage(self):
        return [{'sessionId': sid, 'generation': row.get('generation'),
                 'updatePending': bool(row.get('update_pending'))}
                for sid, row in self.workers.items() if row['process'].returncode is None]

    def configure_retention(self, settings):
        from .runtime_retention import validate_retention
        updated = validate_retention(settings)
        if updated['max_background_starts'] != self.retention.settings['max_background_starts']:
            raise ValueError('Changing background startup concurrency requires a host restart.')
        self.retention.settings = updated
        self.retention.wake()

    def _load_consumer_runtime(self, folder, checksum, *, qualification=None):
        """Reuse process-wide verification for one exact immutable package."""
        from . import consumer_runtime
        return consumer_runtime.cached_load_runtime(
            folder, checksum, qualification=qualification, loader=consumer_runtime.load_runtime
        )

    async def prewarm_consumer_runtime(self) -> None:
        """Pre-verify the selected immutable consumer bundle off the first-reply critical path."""
        if self.command or self._closed:
            return
        bundle = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
        checksum = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE_SHA256')
        if not bundle or not checksum:
            return
        def _warm():
            if self._closed:
                return
            if os.environ.get('AMPLIFIER_RUNTIME_IMMUTABLE') == '1':
                try:
                    same_prefix = Path(sys.prefix).resolve() == Path(bundle).resolve() / 'python'
                except OSError:
                    same_prefix = False
                if same_prefix:
                    from .consumer_updates import running_runtime
                    running_runtime(self.home)
                    return
            self._load_consumer_runtime(bundle, checksum)
        try:
            await asyncio.to_thread(_warm)
        except Exception:
            # Actual chat admission will surface any real verification failure cleanly.
            pass

    def _consumer_runtime(self, generation, *, home=None, session=None):
        """Choose executable bytes, independently of custom content readiness.

        A composed release never silently downgrades a provider because a custom
        behavior is enabled. For non-composed packaged runtimes, valid custom
        bundle registrations and profile references are admitted through
        ``configuration_references(..., allow_custom_bundles=True)`` so non-executable
        bundle content can fall through to Foundation resolution while all
        configured executable module sources must still be captured in the
        packaged release; any uncaptured executable package referenced at load
        time is denied inside the worker with ``SourceResolutionDenied``.
        Existing/suspended workers keep their original binding. Payload
        verification is once per selected immutable bundle per manager, rather
        than a full installation scan for each chat.
        """
        if self.command:
            return None
        bundle = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
        checksum = os.environ.get('AMPLIFIER_CONSUMER_BUNDLE_SHA256')
        if not bundle and not checksum:
            return None
        if not bundle or not checksum:
            raise RuntimeStartupError('The packaged runtime selection is incomplete. Repair this installation before starting a chat.')
        selected = self._load_consumer_runtime(bundle, checksum)
        from .consumer_runtime import channel_selected
        channel = channel_selected(selected)
        if generation and not channel:
            return None
        if session is not None:
            if session.get('bundleReplacement') is not None:
                if channel:
                    raise RuntimeStartupError('Switching bundles is not available with this installed runtime.')
                return None
            if channel:
                # Preparation validates the effective plan and admits executable
                # sources, including per-account provider failures. Raw saved
                # configuration is not a second executable selection.
                return selected
            from .host.config import read_config
            config = read_config(session['workspace'], home=home,
                                 session_id=native_execution_id(session, include_native_identity=False) or session['id'])
            runtime_id = native_execution_id(session) or session['id']
            from .session_files import validate_id
            validate_id(runtime_id)
            edited_path = Path(home) / 'sessions' / runtime_id / 'configuration.json'
            edited = None
            if edited_path.exists():
                if edited_path.stat().st_size > 1024 * 1024:
                    return None
                edited = json.loads(edited_path.read_text())
                if not isinstance(edited, dict):
                    return None
            # A normal AI connection can carry its authored provider source.
            # Use the bundled interpreter when each executable source is explicitly
            # captured in this release; custom bundle registrations may fall through
            # to Foundation content resolution, while unknown executable sources
            # still need retained proof.
            from .consumer_runtime import configuration_references
            references = configuration_references(selected, config,
                [session.get('bundle') or config.active_bundle], edited=edited,
                allow_custom_bundles=True)
            if references is None:
                return None
            for reference in references:
                # Corruption of an included source is an error, not a reason
                # to resolve a fresh copy or quietly contact a package index.
                selected.admit(reference, base_path=config.workspace)
        return selected

    def _command(self, release=_CURRENT_GENERATION, *, home=None, packaged=_CURRENT_GENERATION):
        if self.command:
            return list(self.command)
        worker = Path(__file__).with_name("runtime_worker.py")
        home = Path(home or self.home or os.environ.get("AMPLIFIER_WEB_HOME", Path.home() / ".amplifier-unified"))
        generation = None if release is _CURRENT_GENERATION else release
        if packaged is _CURRENT_GENERATION:
            packaged = self._consumer_runtime(generation, home=home)
        if packaged is not None:
            # The worker script is delivered with this host; its dependencies
            # and declared module sources come from the selected private Python,
            # never shadowed by ambient user site-packages.
            return [str(packaged.python), '-B', '-s', str(worker)]
        return [sys.executable, '-B', str(worker)]

    @staticmethod
    def project_path(command):
        """Return the runtime project's path from a uv command without offsets."""
        try:
            project = command.index("--project") + 1
            return command[project]
        except (ValueError, IndexError) as exc:
            raise RuntimeError("The runtime command does not identify a uv project.") from exc

    def _check_preparation_cleanup(self, sid):
        preparation = self._preparations.get(sid)
        if preparation and preparation.get('cleanup_error') is not None:
            raise RuntimeStartupError(
                'Windows worker cleanup is unconfirmed; generation protection and '
                'preparation ownership are retained. No new command was sent.'
            ) from preparation['cleanup_error']

    async def start(self, session: dict, emit: Emitter, *, preserve_emit=False, guard=None, preserve_configuration=False):
        sid = session["id"]
        from .new_chat import establish_inherited
        establish_inherited(self.home, session)
        while True:
            async with self._admission(sid, pre_input_start=True):
                if guard is not None: guard()
                current = self.workers.get(sid)
                if (current and current["process"].returncode is None
                        and current["ready"].done() and not current["ready"].cancelled()
                        and not current["ready"].exception()):
                    from .shared_state import mounted_configuration_stamp
                    baseline = current.get('configurationStamp')
                    if baseline is not None and mounted_configuration_stamp(
                            current['start_session']['workspace'], current['runtime_id'],
                            self.home or os.environ.get("AMPLIFIER_WEB_HOME", Path.home() / ".amplifier-unified"),
                            extra_paths=current.get('configurationInputs', ())) != baseline:
                        if (not self.retention.eligible(current)
                                or self.retention.is_protected(sid, exclude_current=True)
                                or sid in self._ephemeral_mcp):
                            raise RuntimeStartupError(_PREVIOUS_SETTINGS_IN_USE)
                        pending = self.retention.schedule(sid, current)
                    else:
                        pending = None
                else:
                    pending = None
                if pending is None:
                    await self._start_locked(session, emit, preserve_emit=preserve_emit, guard=guard,
                        **({'preserve_configuration': True} if preserve_configuration else {}))
                    return
            await asyncio.wait_for(asyncio.shield(pending), self.retention.reply_timeout)
            if self.workers.get(sid) is current:
                raise RuntimeStartupError(_PREVIOUS_SETTINGS_IN_USE)

    @asynccontextmanager
    async def _admission(self, sid, *, pre_input_start=False):
        refused = None
        while True:
            async with self._locks.setdefault(sid, asyncio.Lock()):
                if self._closed:
                    raise RuntimeHostClosingError()
                self._check_preparation_cleanup(sid)
                row = self.workers.get(sid)
                retirement = row.get('retirement_task') if row else None
                stopping = row.get('stop_task') if row else None
                if stopping is not None:
                    if stopping.done():
                        if self._process_confirmed_dead(row):
                            await self._release_dead_row(sid, row, include_reader=True)
                            yield
                            return
                        # A failed shutdown cannot reopen an unconfirmed live row.
                        raise RuntimeError('Worker shutdown was not confirmed. No new command was sent; inspect shutdown before retrying.')
                    pending = stopping
                elif retirement is not None and not retirement.done():
                    pending = retirement
                elif (row and row.get('update_pending') and self.retention.eligible(row)
                        and row is not refused and sid not in self._ephemeral_mcp
                        and not self.retention.is_protected(sid, exclude_current=pre_input_start)):
                    # Admission wins races with the periodic retirement sweep.
                    # Wait for the same acknowledged handshake before new work.
                    pending = self.retention.schedule(sid, row)
                else:
                    yield
                    return
            # session.closed can be published before the OS process exits.
            # Never admit work to that closing owner, including after a user
            # Stop. Waiting outside the lock neither cancels nor replays it.
            try:
                result = await asyncio.wait_for(asyncio.shield(pending), self.retention.reply_timeout)
                if result is False:
                    # A held resource refused retirement. Let this admission
                    # reach its retained owner (including cleanup controls),
                    # rather than immediately repeating the same retirement.
                    refused = row
            except asyncio.CancelledError:
                if self._closed and not asyncio.current_task().cancelling():
                    raise RuntimeHostClosingError() from None
                raise
            except TimeoutError as exc:
                raise RuntimeError('Worker shutdown is still being confirmed. No new command was sent; retry after it settles.') from exc

    async def _start_locked(self, session, emit, *, preserve_emit=False, guard=None, preserve_configuration=False):
        # Host callbacks only: no command argument can authorize a restart.
        if preserve_configuration and guard is None:
            raise ValueError('Placement-only startup requires the retained host operation guard.')
        if session.get('bundleReplacement', {}).get('deferred') and guard is None:
            raise RuntimeStartupError('Deferred bundle replacement requires its host admission guard.')
        if guard is not None: guard()
        if self._closed:
            raise RuntimeHostClosingError()
        sid = session["id"]
        self._check_preparation_cleanup(sid)
        if self._preparations.get(sid, {}).get('input_configuration'):
            raise RuntimeStartupError('Next message preparation is already in progress. No input was sent.')
        self._check_execution(sid, session)
        configuration_revision = self._configuration_revision()
        self._retired.pop(sid, None)
        mcp_attachment = self._ephemeral_mcp.get(sid)
        current = self.workers.get(sid)
        if current and current["process"].returncode is None:
            if session.get('bundleReplacement') is not None:
                raise RuntimeError('The conversation already has a worker. Retry the bundle change after it settles.')
            if current.get('preparation_error'):
                raise current['preparation_error']
            if not preserve_emit:
                current["emit"] = emit
            current['start_session'] = {key: session[key] for key in (
                'id', 'workspace', 'workingDirectory', 'executionRevision', 'interruptionRevision', 'bundle', 'selection',
                'runtimeSessionId', 'nativeIdentity', 'forkContext', 'sideChat') if key in session}
            await asyncio.wait_for(asyncio.shield(current["ready"]), self.startup_timeout)
            return
        await emit("runtime.status", {"sessionId": sid, "status": "starting", "phase": "runtime-setup",
            "detail": "Preparing this chat’s setup…", "elapsedSeconds": 0})
        from .host.config import worker_environment
        from .updates import active_release
        from .host.config import app_home
        home = self.home or app_home()
        from .generation_leases import acquire
        reservation = None
        source_reservation = None
        proc = lease = windows_owner = startup_stderr_task = None
        startup_stderr = []
        if guard is not None: guard()
        if self._preparations.get(sid, {}).get('input_configuration'):
            raise RuntimeStartupError('Next message preparation is already in progress. No input was sent.')
        preparation = {"stopped": self._closed, "shutdown": self._closed, "task": None,
                       "runtimeOwnerId": str(uuid.uuid4()), "started_at": time.monotonic()}
        self._preparations[sid] = preparation
        heartbeat = asyncio.create_task(self._preparation_progress(sid, preparation, emit))
        try:
            try:
                # A folder whose path Windows cannot hold in the chat's saved files: say so, in
                # place of a worker that stops at its first write. Before anything is reserved.
                from .participant_capabilities import capabilities_for
                from .session_files import chat_files_identity, chat_folder_too_long
                too_long = (chat_folder_too_long(session.get('workspace'), chat_files_identity(session))
                            if capabilities_for(session).native_history_io else None)
                if too_long:
                    raise RuntimeStartupError(too_long + ' This attempt did not send your message.')
                from .execution_suspension import (read as read_suspension, pending, retained, verify_runtime,
                    runtime_binding, packaged_binding, verify_packaged_runtime)
                runtime_id = native_execution_id(session) or sid
                suspended = read_suspension(home, runtime_id)
                packaged_runtime = None
                if retained(suspended) and suspended.get('kind') == 'child':
                    raise RuntimeStartupError('A delegated execution cannot be started as a root.')
                if pending(suspended):
                    if (suspended['state'] != 'paused'
                            or suspended['interruptionRevision'] != session.get('interruptionRevision', 0)):
                        raise RuntimeStartupError('The saved execution is unconfirmed or was canceled; no work was resumed.')
                    if suspended['runtime'].get('kind') == 'packaged':
                        packaged_runtime = await asyncio.to_thread(verify_packaged_runtime, home, suspended['runtime'],
                            load=self._load_consumer_runtime, identity=runtime_id)
                        generation = source_generation = None
                    else:
                        generation, source_generation = verify_runtime(home, suspended['runtime'])
                    execution_runtime = suspended['runtime']
                else:
                    generation = active_release(home).get('current')
                    source_generation = generation
                    execution_runtime = None
                if (not self.command and not pending(suspended)
                        and (os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
                             or os.environ.get('AMPLIFIER_CONSUMER_BUNDLE_SHA256'))):
                    packaged_runtime = await asyncio.to_thread(
                        self._consumer_runtime, generation, home=home, session=session)
                if packaged_runtime is not None:
                    # The installed package has its own exact lifetime binding;
                    # it never borrows the older component generation's receipt.
                    generation = source_generation = None
                reservation = acquire(home, generation, os.getpid())
                if (not self.command and packaged_runtime is None and not pending(suspended)
                        and os.environ.get('AMPLIFIER_CONSUMER_BUNDLE')
                        and os.environ.get('AMPLIFIER_CONSUMER_BUNDLE_SHA256')):
                    from .consumer_runtime import PrebuiltRuntimeUnavailable
                    raise RuntimeStartupError(str(PrebuiltRuntimeUnavailable()))
                if preparation["stopped"]:
                    raise _preparation_stop_error(preparation, "Runtime preparation was stopped before worker spawn.")
                source_reservation = acquire(home, source_generation, os.getpid())
                if execution_runtime is None and not self.command:
                    execution_runtime = (packaged_binding(home, packaged_runtime) if packaged_runtime is not None
                                         else runtime_binding(home, generation, source_generation))
                environment = {**worker_environment(), 'AMPLIFIER_WEB_HOME': str(home),
                               'AMPLIFIER_UNIFIED_RELEASE': source_generation or ''}
                for name in ('AMPLIFIER_CONSUMER_BUNDLE', 'AMPLIFIER_CONSUMER_BUNDLE_SHA256',
                             'AMPLIFIER_RUNTIME_IMMUTABLE', 'AMPLIFIER_RUNTIME_CONTENT'):
                    environment.pop(name, None)
                if packaged_runtime is not None:
                    environment.update(packaged_runtime.environment())
                if source_generation and (Path(home)/'updates/releases'/source_generation/'profiles-qualified.json').exists():
                    environment['AMPLIFIER_RUNTIME_IMMUTABLE'] = '1'
                # Finish fallible host reads before a process can exist without
                # readers or a registered cleanup owner.
                update_pending = packaged_runtime is None and generation != active_release(home).get('current')
                if guard is not None: guard()
                command = self._command(source_generation, home=home, packaged=packaged_runtime)
                if _WINDOWS:
                    from .windows_jobs import CleanupError, WindowsOwnedProcess
                    try:
                        job = await WindowsOwnedProcess.start(command, cwd=os.getcwd(), env=environment,
                            trusted_python=getattr(sys, '_base_executable', None))
                    except CleanupError as cleanup:
                        # The primitive can retain a job before returning an
                        # adapter. Its module list is not durable generation
                        # protection: keep the host reservations and owner here.
                        preparation.update(cleanup_error=cleanup, windows_job=cleanup.owner)
                        raise
                    windows_owner = _WindowsWorkerOwner(job)
                    proc = windows_owner.process
                    # Drain uv/import logs before the real worker handshake.
                    startup_stderr_task = asyncio.create_task(self._drain_stderr(
                        {'windows_owner': windows_owner, 'stderr': startup_stderr}))
                    preparation["task"] = asyncio.create_task(windows_owner.identify(self.startup_timeout))
                    try:
                        await preparation["task"]
                    except asyncio.CancelledError:
                        if asyncio.current_task().cancelling() or not preparation["stopped"]:
                            raise
                        raise _preparation_stop_error(
                            preparation,
                            "Runtime preparation was stopped before worker identity verification.",
                        ) from None
                    finally:
                        preparation["task"] = None
                else:
                    proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=MAX_MESSAGE_BYTES,
                        start_new_session=True, env=environment)
                if preparation["stopped"]:
                    raise _preparation_stop_error(preparation, "Runtime preparation was stopped before input admission.")
                lease = acquire(home, source_generation, proc.pid)
                if windows_owner is None:
                    for candidate in (reservation, source_reservation):
                        if candidate:
                            candidate.unlink(missing_ok=True)
            finally:
                # This await still precedes registration. Cancellation here
                # must enter the same cleanup path as qualification/spawn errors.
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
            if preparation.get('shutdown'):
                raise RuntimeHostClosingError()
            if preparation['stopped']:
                raise _preparation_stop_error(preparation, 'Runtime preparation was stopped before input admission.')
        except BaseException as exc:
            try:
                if proc is not None and proc.returncode is None:
                    if windows_owner is not None:
                        await _terminate_unregistered(proc, windows_owner)
                    else:
                        await _terminate_unregistered(proc)
            except BaseException as cleanup:
                if windows_owner is None or proc.returncode is not None:
                    raise
                preparation.update(cleanup_error=cleanup, windows_job=windows_owner.job,
                                   windows_owner=windows_owner)
            finally:
                # Reaping can propagate a second cancellation after exit. Do
                # not strand its lease, or release it before exit is confirmed.
                if lease and proc is not None and proc.returncode is not None:
                    try:
                        lease.unlink(missing_ok=True)
                    except OSError:
                        pass  # An orphan lease is retained evidence, not an owner.
                if startup_stderr_task is not None:
                    startup_stderr_task.cancel()
                    await asyncio.gather(startup_stderr_task, return_exceptions=True)
            if preparation.get('cleanup_error') is not None:
                await emit('runtime.error', {
                    'sessionId': sid, 'errorType': 'WorkerCleanupError', 'phase': 'worker_startup',
                    'error': 'Windows worker cleanup is unconfirmed; generation protection and preparation ownership are retained. No input was sent.',
                })
                raise preparation['cleanup_error']
            if preparation.get('shutdown'):
                await emit('runtime.ended', {'sessionId': sid, 'status': 'interrupted', 'reason': 'shutdown'})
                if isinstance(exc, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise
                raise RuntimeHostClosingError() from None
            if isinstance(exc, asyncio.CancelledError):
                await emit("runtime.status", {"sessionId": sid, "status": "stopped",
                    "phase": "runtime-setup", "detail": "Preparation cancelled before input admission."})
                raise
            if isinstance(exc, UpdateDeferred):
                raise  # The saved input belongs to the updater. No worker failed.
            if isinstance(exc, RuntimePreparationStopped):
                raise
            # Qualification and spawn failures happen before a worker/readers
            # exist. Settle every caller (input, controls and background warmup)
            # here, not just send(), and retain the sanitized probe facts.
            from .worker_diagnostics import save_startup_failure, diagnostic_reference, setup_failure_detail, _startup_exception_facts
            from .update_diagnostics import exception_type, probe_record, PROBE_PREFIX
            from .session_health import failure_details
            facts = getattr(exc, 'diagnostic_facts', {})
            try:
                probe = probe_record(PROBE_PREFIX + json.dumps(facts.get('probe', {}))) if isinstance(facts, dict) else None
            except Exception:
                probe = None
            kind = (probe or {}).get('errorType') or exception_type(exc)
            detail = failure_details('', kind)
            public = str(exc) if isinstance(exc, RuntimeStartupError) else ('The conversation worker could not start. This attempt did not send your message.'
                      if detail['category'] == 'unknown' else f"{kind}: {detail['summary']} {detail['guidance']}")
            diagnostic = await asyncio.to_thread(save_startup_failure,
                {'runtime_id': native_execution_id(session) or sid,
                 'phase': 'runtime-setup'}, None,
                failure=setup_failure_detail(exc),
                home=home, exception=exc)
            failure = RuntimeStartupError(public)
            failure.startupAttemptId = preparation['runtimeOwnerId']
            failure.startupFailureFacts = _startup_exception_facts(exc)
            if diagnostic:
                failure.diagnostic_path = diagnostic
                failure.args = (public + f' Startup details were saved locally to {diagnostic}.',)
            await emit('runtime.error', {'sessionId': sid, 'error': str(failure),
                'errorType': 'RuntimeStartupError', 'phase': 'worker_startup',
                'startupAttemptId': preparation['runtimeOwnerId'],
                'startupFailureFacts': _startup_exception_facts(exc),
                **diagnostic_reference(failure)})
            raise failure from exc
        finally:
            if preparation.get('cleanup_error') is not None:
                # These host-PID leases protect both source generations even
                # when the unverified worker PID cannot safely own a lease.
                # No automatic retry/release: retained native cleanup failures
                # require separate confirmed zero-process/I/O reconciliation.
                preparation['generation_reservations'] = tuple(
                    candidate for candidate in (reservation, source_reservation) if candidate)
            else:
                self._preparations.pop(sid, None)
                for candidate in (reservation, source_reservation):
                    if candidate:
                        try:
                            candidate.unlink(missing_ok=True)
                        except OSError:
                            pass  # Preserve the original failed setup diagnosis.
        row = {"process": proc, "emit": emit, "runtimeOwnerId": preparation['runtimeOwnerId'], "configurationRevision": configuration_revision, "generation": generation, "source_generation": source_generation, "update_pending": update_pending, "ready": asyncio.get_running_loop().create_future(),
               "pending": {}, "inflight": set(), "inputId": None, "closing": False, "stderr": startup_stderr, "bridge_tasks": set(),
               "started_at": time.monotonic(), "phase": "runtime-setup",
               "detail": "Preparing the pinned Amplifier runtime. First use may install dependencies."}
        self.workers[sid] = row
        if packaged_runtime is not None:
            from .consumer_runtime import channel_selected
            if channel_selected(packaged_runtime):
                row['channel_runtime'] = packaged_runtime.sha256
        if windows_owner is not None:
            row['windows_owner'] = windows_owner
        if session.get('bundleReplacement', {}).get('deferred'):
            row['configuration_guard'] = guard
        row['generation_lease'] = lease
        row['execution_runtime'] = execution_runtime
        if mcp_attachment is not None:
            row["ephemeral_mcp_binding"] = mcp_attachment[0]
        row["reader"] = asyncio.create_task(self._read(sid, row))
        row["stderr_task"] = startup_stderr_task or asyncio.create_task(self._drain_stderr(row))
        row["heartbeat"] = asyncio.create_task(self._progress(sid, row))
        # The worker restores normal history from its checkpoint. Sending the
        # browser's execution logs, catalogs and attachment history is redundant.
        config = {key:session[key] for key in ('id','workspace','workingDirectory','executionRevision','interruptionRevision','bundle','selection','inheritedSelection','forkContext','replaceSavedSelection','bundleReplacement','composerImageReferences','sideChat') if key in session}
        config['id'] = native_execution_id(session) or sid
        config['configurationPendingRevision'] = session.get('configurationPendingRevision', 0)
        if execution_runtime is not None:
            config['_executionRuntime'] = execution_runtime
        config['ownerSessionId'] = sid  # Identity only; workers read current standing policy themselves.
        if preserve_configuration:
            config['_preserveConfiguration'] = True
        row['runtime_id'] = config['id']
        row['start_session'] = {**config, 'id': sid, 'runtimeSessionId': config['id']}
        row['start_session'].pop('replaceSavedSelection', None)
        row['start_session'].pop('bundleReplacement', None)
        row['start_session'].pop('_preserveConfiguration', None)
        # The retired/start-session view remains credential-free. Only the
        # private worker command receives this attachment's transient settings.
        if mcp_attachment is not None:
            config['ephemeralMcpServers'] = mcp_attachment[1]
        row['idle'] = False
        self.retention.wake()
        if session.get('forkContext'):
            config['messages'] = session.get('messages', [])
        try:
            if preparation["stopped"]:
                raise _preparation_stop_error(preparation, "Runtime preparation was stopped before input admission.")
            try:
                if guard is not None: guard()
                self._check_mcp_attachment(sid, row)
                await self._write(row, {"op": "start", "session": config})
            except (BrokenPipeError, ConnectionResetError) as exc:
                # A worker can exit between spawn and stdin.drain(). Let the
                # existing reader retain its exit/diagnostic outcome before
                # cleanup, under the same bounded startup wait. Never retry
                # the write or admit input on an unusable command channel.
                await asyncio.wait_for(asyncio.shield(row["ready"]), self.startup_timeout)
                raise RuntimeStartupError(
                    "The conversation worker connection closed during startup. "
                    "This attempt did not send your message."
                ) from exc
            await asyncio.wait_for(asyncio.shield(row["ready"]), self.startup_timeout)
        except UpdateDeferred:
            # Replacement overtook spawn. Retiring this unused child is maintenance, not a user Stop.
            await self.stop(sid, reason='update')
            raise
        except TimeoutError as exc:
            await self.stop(sid, reason='startup')
            raise RuntimeError(f"Amplifier preparation exceeded {self.startup_timeout:g} seconds and was stopped before accepting your message. Check the configured bundle, then retry.") from exc
        except BaseException as exc:
            await self.stop(sid, reason='shutdown' if self._closed else 'startup')
            if (isinstance(exc, asyncio.CancelledError) and self._closed
                    and row.get('stop_reason') == 'shutdown' and not asyncio.current_task().cancelling()):
                # close() cancelled this owner's readiness future, not the
                # caller task. Preserve external cancellation as cancellation.
                raise RuntimeHostClosingError() from None
            raise

    async def _progress(self, sid, row):
        while not row["ready"].done() and not row["closing"]:
            await asyncio.sleep(self.progress_interval)
            if not row["ready"].done() and not row["closing"]:
                await self._emit_progress(sid, row)

    async def _preparation_progress(self, sid, preparation, emit):
        while not preparation["stopped"]:
            await asyncio.sleep(self.progress_interval)
            if preparation["stopped"]:
                return
            await emit("runtime.status", {"sessionId": sid, "status": "starting",
                "phase": "runtime-qualification", "preparationProgress": True,
                "detail": preparation.get("detail", "Qualifying the inherited runtime; no task input has been sent."),
                "elapsedSeconds": round(time.monotonic() - preparation["started_at"], 2)})

    async def _emit_progress(self, sid, row):
        await row["emit"]("runtime.status", {"sessionId": sid, "status": "starting",
            "phase": row["phase"], "detail": row["detail"],
            "elapsedSeconds": int(time.monotonic() - row["started_at"]),
            "preparationProgress": True})

    async def _drain_stderr(self, row):
        stream = _worker_pipes(row).stderr
        # Logs need no protocol-line semantics. Chunked reads also drain an
        # unbroken/saturated stderr line without the StreamReader 64 KiB limit.
        async def read():
            return await (stream.read(4096) if row.get('windows_owner') else stream.readline())
        while line := await read():
            # Keep diagnostics local and bounded; never stream arbitrary SDK logs
            # (which can contain prompts/credentials) into browser state.
            from .worker_diagnostics import redact_diagnostic
            row["stderr"].append(redact_diagnostic(line.decode(errors="replace"))[-2000:])
            del row["stderr"][:-30]

    async def _write(self, row, data):
        stream = _worker_pipes(row).stdin
        stream.write(encode_message(data))
        await stream.drain()

    async def _bridge(self, sid, row, data, *, dequeued_ns=None):
        from .performance_diagnostics import PhaseTiming, BRIDGE_TIMING, timing_metadata, TIMING_ENABLED
        observed = timing_metadata(data.get('_timing'))
        timing = None
        if TIMING_ENABLED and observed.get('kind') == 'bridge' and observed.get('bridgeId') == data.get('id'):
            timing = PhaseTiming(kind='host.bridge', bridgeId=data['id'], operation=data['operation'],
                **{key: observed[key] for key in ('invocationId', 'toolCallId', 'runtimeSessionId', 'generationId')
                   if key in observed})
            if dequeued_ns is not None:
                timing.marks['dequeued'] = dequeued_ns
            timing.mark('start')
        token = BRIDGE_TIMING.set(timing)
        outcome = 'completed'
        try:
            try:
                if self.workers.get(sid) is not row or row.get("closing") or row.get("yielded") or row.get("yielding") or row["process"].returncode is not None:
                    raise RuntimeError("The calling runtime no longer owns this bridge.")
                if timing:
                    timing.mark('handler.start')
                try:
                    if data['operation'] == 'configuration.nextMessage.admit':
                        guard = row.get('configuration_guard')
                        if guard is None:
                            raise RuntimeError('No deferred bundle application owns this worker.')
                        guard()
                        result = {'allowed': True}
                    else:
                        if not self.app_bridge:
                            raise RuntimeError("App controls are not connected")
                        result = await self.app_bridge(data["operation"], {**data.get("args", {}),
                            "_runtimeOwnerId": row["runtimeOwnerId"]}, sid)
                finally:
                    if timing:
                        timing.mark('handler.end')
                reply = {"op": "bridge.result", "id": data["id"], "result": result}
            except Exception as exc:
                outcome = 'failed'
                reply = {"op": "bridge.result", "id": data["id"], "error": str(exc)}
                if isinstance(getattr(exc, '_handoff_disposition', None), dict):
                    reply['_handoffDisposition'] = exc._handoff_disposition
            if row["process"].returncode is None:
                if timing:
                    timing.mark('reply.start')
                try:
                    await self._write(row, reply)
                except ValueError as exc:
                    outcome = 'failed'
                    await self._write(row, {"op":"bridge.result","id":data["id"],"error":str(exc)})
                if timing:
                    timing.mark('reply.end')
        except BaseException as exc:
            outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed'
            raise
        finally:
            BRIDGE_TIMING.reset(token)
            if timing:
                timing.active = False
                timing.mark('end')
                try:
                    if self.performance_diagnostics is not None:
                        self.performance_diagnostics.record_runtime_timing(sid, timing.snapshot(outcome))
                except Exception:
                    pass

    async def _cancel_capacity_bridge(self, sid, row, bridge):
        bridge['task'].cancel()
        await asyncio.gather(bridge['task'], return_exceptions=True)
        # Cancellation is not evidence that an already admitted call was unused.
        # The private accounting operation only marks an exact existing receipt
        # uncertain; it cannot invent a receipt or free an allowance.
        if self.workers.get(sid) is row and self.app_bridge:
            await self.app_bridge('capacity.abandoned', bridge['args'], sid)

    async def _read(self, sid, row):
        from .runtime_event_batches import (BufferedLines, EventSink, MAX_BYTES, ObservationTurns,
                                           finish_owned, observation, starting_observation, terminal)
        from . import performance_diagnostics
        stdout = _worker_pipes(row).stdout
        lines = BufferedLines(row['windows_owner'].stdout if row.get('windows_owner') else stdout)
        turns = ObservationTurns()
        worker_failure = None

        def terminal_event(data):
            if not isinstance(data, dict) or data.get('op') or data.get('type') != 'execution.event':
                return None
            payload = data.get('event')
            if not terminal('execution.event', payload):
                return None
            # Only one current worker's root receipt; child identity is retained.
            if payload.get('rootSessionId') not in (sid, row.get('runtime_id')):
                return None
            payload = dict(payload)
            for key in ('sessionId', 'rootSessionId'):
                if payload.get(key) == row.get('runtime_id'):
                    payload[key] = sid
            event = normalize_event({**data, 'event': payload}, sid, row['inputId'])
            if event and row.get('runtimeOwnerId'):
                event[1]['runtimeOwnerId'] = row['runtimeOwnerId']
            return event

        def receipt_event(data):
            event = terminal_event(data)
            if event is not None:
                return event
            if not isinstance(data, dict) or data.get('op'):
                return None
            # These exact worker frames contain observations only. Unknown
            # fields, child roots, authority and lifecycle remain flush barriers.
            identity_fields = {'sessionId', 'session_id', 'rootSessionId', 'root_session_id'}
            if any(data.get(key) not in (None, sid, row.get('runtime_id')) for key in identity_fields):
                return None
            kind = data.get('type')
            allowed = {
                'runtime.activity': {'type', 'phase', 'detail', 'activeWorkers', 'retryAttempt', 'retryMax'},
                'runtime.bridge': {'type', 'bridgeId', 'operation', 'generation_id', 'timeoutSeconds',
                                   'runtimeSessionId', 'action', 'phase', 'elapsedSeconds', 'errorType'},
                'runtime.timing': {'type', 'timing'},
            }.get(kind)
            if allowed is None or set(data) - allowed - identity_fields:
                return None
            if kind == 'runtime.bridge' and data.get('runtimeSessionId') not in (None, sid, row.get('runtime_id')):
                return None
            event = normalize_event(data, sid, row['inputId'])
            return event if event is not None and observation(*event) else None

        decoded = None

        async def deliver_batch(line, event, sink):
            def accept(candidate):
                nonlocal decoded
                if row['emit'] is not sink:
                    return None
                try:
                    data = json.loads(candidate)
                except (ValueError, UnicodeDecodeError):
                    return None
                result = receipt_event(data)
                if result is None:
                    decoded = (candidate, data)
                return result
            events = await lines.collect(line, event, accept)
            # start/takeover may replace the callback during the fairness yield,
            # just as in the single-event path. Never call a retired callback.
            sink = row['emit']
            if isinstance(sink, EventSink):
                await sink.batch(events)
            else:
                for kind, payload in events:
                    await row['emit'](kind, payload)
            # Delivery succeeded durably before lifecycle bookkeeping advances.
            for _, payload in events:
                if payload.get('lifecycle') == 'background':
                    row.setdefault('backgroundCalls', set()).add(payload['id'])

        reported_error = None
        reader_reason, reader_phase, reader_frame = 'eof', 'read', 'none'
        reader_facts = {'errors': [], 'truncated': False}
        reader_exit, reader_cleanup = None, 'not_requested'
        try:
            while True:
                reader_phase = 'read'
                line = await lines.next()
                if not line:
                    break
                reader_phase = 'dispatch'
                dequeued_ns = time.monotonic_ns() if performance_diagnostics.TIMING_ENABLED else None
                try:
                    data = decoded[1] if decoded is not None and line is decoded[0] else json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    turns.reset()
                    await asyncio.sleep(0)
                    continue
                finally:
                    decoded = None
                if not isinstance(data, dict):
                    turns.reset()
                    await asyncio.sleep(0)
                    continue
                # Fixed labels only; never retain worker-supplied strings.
                reader_frame = ('reply' if data.get('op') == 'reply' else
                                'bridge' if data.get('op') == 'bridge' else
                                {'runtime.ready': 'ready', 'runtime.progress': 'progress',
                                 'runtime.status': 'status', 'runtime.error': 'error',
                                 'execution.event': 'execution'}.get(data.get('type'), 'other')
                                if type(data.get('type')) is str else 'other')
                sink = row['emit']
                event = terminal_event(data) if isinstance(sink, EventSink) and len(line) <= MAX_BYTES else None
                if event is not None:
                    turns.reset()
                    # Cancellation cannot abandon already consumed receipts.
                    # The bounded collector never waits for another full line.
                    await finish_owned(deliver_batch(line, event, sink))
                    continue
                # Buffered progress uses the unchanged single-event reducer.
                # A bounded prefix gets one fairness turn, not a competing save
                # per frame. Commands, lifecycle, unknown and child frames keep
                # their ordered yield boundary; no bytes are read ahead here.
                if turns.yield_before(len(line), isinstance(sink, EventSink) and
                        starting_observation(data, (sid, row.get('runtime_id')))):
                    await asyncio.sleep(0)
                if data.get("op") == "bridge":
                    task = asyncio.create_task(self._bridge(sid, row, data, dequeued_ns=dequeued_ns))
                    row["bridge_tasks"].add(task)
                    task.add_done_callback(row["bridge_tasks"].discard)
                    if data.get('operation') == 'capacity.admit' and data.get('args', {}).get('waitForCapacity'):
                        row.setdefault('capacity_bridges', {})[data['id']] = {'task': task, 'args': data['args']}
                    elif data.get("operation") == "mcp.skills":
                        row.setdefault("skill_bridges", {})[data["id"]] = task
                elif data.get('op') in {'bridge.cancel', 'bridge.received'}:
                    skill = row.get("skill_bridges", {}).pop(data.get("id"), None)
                    if skill and data["op"] == "bridge.cancel" and self.workers.get(sid) is row:
                        skill.cancel()
                    bridge = row.get('capacity_bridges', {}).pop(data.get('id'), None)
                    if bridge and data['op'] == 'bridge.cancel' and self.workers.get(sid) is row:
                        task = asyncio.create_task(self._cancel_capacity_bridge(sid, row, bridge))
                        row['bridge_tasks'].add(task)
                        task.add_done_callback(row['bridge_tasks'].discard)
                elif data.get("op") == "reply":
                    row["inflight"].discard(data.get("id"))
                    tracked_input = row.get('sendInputs', {}).pop(data.get('id'), None)
                    peer_input = tracked_input if isinstance(tracked_input, dict) else None
                    input_id = None if peer_input else tracked_input
                    future = row["pending"].get(data.get("id"))
                    error = _worker_error(data) if data.get('error') else None
                    if error is not None:
                        from .worker_diagnostics import validate_command_failure_facts
                        facts = validate_command_failure_facts(data.get('failureFacts'))
                        # Origin is established by this reader branch, never by
                        # worker-supplied prose. This is diagnostic evidence only:
                        # a reply error does not establish non-admission.
                        error._runtime_failure_witness = {
                            'schema': 1, 'origin': 'worker_reply',
                            'factsStatus': 'valid' if facts is not None else 'invalid',
                            **(facts if facts is not None else {'errors': [], 'truncated': False})}
                    if isinstance(error, RuntimeStartupError):
                        row['preparation_error'] = error
                        reported_error = str(error)
                        from .worker_diagnostics import diagnostic_reference
                        await row['emit']('runtime.error', {'sessionId': sid,
                            'error': str(error), 'errorType': 'RuntimeStartupError',
                            'phase': 'worker_startup', 'moduleFailures': error.failures,
                            **diagnostic_reference(error)})
                        if input_id:
                            # Only first sends are tracked here. A rejected
                            # retry cannot settle its earlier uncertain attempt.
                            await row['emit']('runtime.delivery', {'sessionId': sid,
                                'inputId': input_id, 'delivery': 'failed'})
                    if future and not future.done():
                        if error:
                            future.set_exception(error)
                        else:
                            future.set_result(data.get("result"))
                    result = data.get('result')
                    if (peer_input and not error and isinstance(result, dict)
                            and self.workers.get(sid) is row
                            and result.get('inputId', peer_input['inputId']) == peer_input['inputId']):
                        # Control replies can outlive their caller just like sends.
                        # Retain exact admission evidence, never another submission.
                        await row['emit']('runtime.delivery', {'sessionId': sid,
                            **peer_input, 'peerAdmission': result})
                    if (input_id and not data.get('error') and isinstance(result, dict)
                            and result.get('accepted') is True and result.get('inputId', input_id) == input_id):
                        # The HTTP caller may already have timed out. Reconcile
                        # only this send's receipt, without changing turn state.
                        await row['emit']('runtime.delivery', {'sessionId': sid, 'inputId': input_id})
                elif data.get("type") == "runtime.progress":
                    if not row["ready"].done() and not row["closing"]:
                        row["phase"] = data.get("phase", row["phase"])
                        row["detail"] = data.get("detail", row["detail"])
                        await self._emit_progress(sid, row)
                elif data.get("type") == "runtime.ready":
                    if not row["ready"].done():
                        # uv is the managed launcher, not necessarily the Python
                        # worker. Bind configuration effects to the identity on
                        # this worker's own pipe, scoped to the started session.
                        identity = data.get("workerIdentity")
                        owner = row.get('windows_owner')
                        if owner is not None:
                            if (not isinstance(identity, dict)
                                    or identity.get('sessionId') != row.get('runtime_id')
                                    or type(identity.get('pid')) is not int
                                    or identity['pid'] != owner.process.pid):
                                raise RuntimeError('Windows ready identity differs from its verified worker')
                            owner.job.verify_member(owner.process.pid, owner.created)
                        if (isinstance(identity, dict)
                                and identity.get("sessionId") == row.get("runtime_id")
                                and type(identity.get("pid")) is int and identity["pid"] > 0):
                            row["native_worker_pid"] = identity["pid"]
                            native_owner = identity.get('owner')
                            if (isinstance(native_owner, dict) and native_owner.get('pid') == identity['pid']
                                    and native_owner.get('app') == 'amplifier-unified'
                                    and native_owner.get('acquisition_id')):
                                row['native_writer'] = {key: native_owner.get(key) for key in
                                    ('hostname', 'app', 'pid', 'acquisition_id')}
                        row["ready"].set_result(data.get("report", {}))
                    # Private mount inputs never enter public readiness/state.
                    if isinstance(data.get("configurationInputs"), list) and isinstance(data.get("configurationStamp"), list):
                        row["configurationInputs"] = data["configurationInputs"]
                        row["configurationStamp"] = data["configurationStamp"]
                        path = data.get("sessionSettingsPath")
                        matches = [entry for entry in data["configurationStamp"]
                                   if isinstance(entry, list) and len(entry) == 2
                                   and entry[0] == path]
                        if isinstance(path, str) and len(matches) == 1:
                            row["sessionSettingsPath"] = path
                    row["idle"] = True
                    row["idle_at"] = self.retention.clock()
                    self.retention.wake()
                    await row["emit"]("runtime.status", {"sessionId": sid, "status": "ready", "phase": "ready",
                        "detail": "Amplifier is ready.", "elapsedSeconds": int(time.monotonic() - row["started_at"]),
                        "runtimeOwnerId": row['runtimeOwnerId'], "configurationRevision": row['configurationRevision'],
                        "report": data.get("report", {})})
                elif data.get("type") == "runtime.ownership":
                    row['yielded'] = data.get('status') == 'yielded'
                    row['yielding'] = data.get('status') in {'yielding', 'yield-failed'}
                    await row['emit']('runtime.ownership', {'sessionId': sid,
                        **{key: data[key] for key in ('status', 'source', 'detail') if key in data}})
                elif data.get("type") == "runtime.error":
                    if row.get('startup_failure_reported'):
                        # A failed readiness future is done, but is not READY.
                        # Teardown must not replace that attempt's first cause.
                        continue
                    if 'terminalFailure' in data:
                        # This is supplemental metadata, not a new failure or
                        # startup exception. Invalid/unsupported captures cannot
                        # be downgraded into an uncorrelated generic exit.
                        normalized = normalize_event(data, sid)
                        if (self.workers.get(sid) is row and not row['closing']
                                and row['ready'].done() and normalized):
                            await row['emit'](*normalized)
                        continue
                    from .session_health import failure_details
                    from .worker_diagnostics import validate_command_failure_facts
                    # Retain the originating worker error separately from the
                    # host's later EOF. Only closed facts survive; no worker
                    # prose/paths enter the causal witness or change admission.
                    if worker_failure is None:
                        # Shutdown can fail secondarily. Later/better-shaped
                        # evidence must not replace the first observed cause.
                        facts = validate_command_failure_facts(data.get('failureFacts'))
                        source = data.get('failureSource')
                        worker_failure = {
                            'source': source if type(source) is str and source in {'execution', 'stdin'} else 'other',
                            'factsStatus': 'valid' if facts is not None else
                                'invalid' if 'failureFacts' in data else 'missing',
                            **(facts if facts is not None else {'errors': [], 'truncated': False})}
                    failure = _worker_error(data)
                    diagnostic = None
                    startup = not row['ready'].done()
                    startup_facts = None
                    if startup and not isinstance(failure, SessionInUseError):
                        from .worker_diagnostics import receipt_path, save_startup_failure, validate_startup_failure_facts
                        startup_facts = validate_startup_failure_facts(data.get('startupFailureFacts'))
                        diagnostic = receipt_path(data.get("diagnosticReceipt"))
                        if diagnostic is None:
                            # A handled worker error can race the final stderr.
                            # Wait only briefly; failure must not hang on a worker
                            # that reports an error without closing its streams.
                            try:
                                await asyncio.wait_for(asyncio.shield(row["stderr_task"]), 0.2)
                            except Exception:
                                pass
                            diagnostic = await asyncio.to_thread(save_startup_failure, row, None,
                                failure=data.get("error") or str(failure))
                        from .module_failures import ConfiguredModuleError
                        if not isinstance(failure, ConfiguredModuleError):
                            from .session_health import failure_details
                            detail = failure_details(data.get("error"), data.get("errorType"))
                            labels = {'authentication': 'AuthenticationError', 'rate_limit': 'RateLimitError',
                                      'context_limit': 'ContextLengthError', 'invalid_image': 'InvalidImageError',
                                      'tool_configuration': 'ToolConfigurationError', 'provider_selection': 'ProviderSelectionError',
                                      'runtime_dependency': 'RuntimeDependencyError',
                                      'bundle_configuration': detail['errorType']}
                            label = labels.get(detail['category'])
                            # Publish only our bounded classification and guidance,
                            # never the original provider payload or exception text.
                            public = (f"{label}: {detail['summary']} {detail['guidance']}" if label
                                      else "The conversation worker could not start.")
                            failure = RuntimeStartupError(public)
                        if diagnostic:
                            failure.diagnostic_path = diagnostic
                        failure.startupAttemptId = row['runtimeOwnerId']
                        if startup_facts is not None:
                            failure.startupFailureFacts = startup_facts
                    error = str(failure)
                    reported_error = error
                    if not row["ready"].done():
                        row["ready"].set_exception(failure)
                    if isinstance(failure, SessionInUseError):
                        await row["emit"]("runtime.ownership", {"sessionId": sid, "status": "blocked", "owner": failure.owner})
                    else:
                        from .module_failures import ConfiguredModuleError
                        execution_failure = None
                        if not startup and isinstance(data.get('executionFailure'), dict):
                            from .support_diagnostics import public_execution_failure
                            execution_failure = public_execution_failure(data['executionFailure'])
                            if execution_failure and execution_failure['runtimeSessionId'] != row['runtime_id']:
                                execution_failure = None
                        await row["emit"]("runtime.error", {"sessionId": sid, "error": error,
                            **({"errorType": "RuntimeStartupError"} if startup else
                               {"errorType": failure_details(error, data["errorType"])["errorType"]} if data.get("errorType") else {}),
                            **({'phase': 'worker_startup'} if startup else {}),
                            **({'event': 'persistence.failed'} if data.get('event') == 'persistence.failed' else {}),
                            **({'executionFailure': execution_failure,
                                **({'generationId': execution_failure['generationId']}
                                   if execution_failure.get('generationId') else {})}
                               if execution_failure else {}),
                            **({'startupAttemptId': row['runtimeOwnerId'],
                                **({'startupFailureFacts': startup_facts} if startup_facts is not None else {})}
                               if startup else {}),
                            **({"diagnosticReceipt": diagnostic.name} if diagnostic else {}),
                            **({"moduleFailures": failure.failures} if isinstance(failure, ConfiguredModuleError) else {})})
                        if startup:
                            row['startup_failure_reported'] = True
                elif data.get("type") == "history.revised":
                    await row["emit"]("history.revised", {**data, "sessionId": sid})
                elif data.get("type") in {"approval.requested", "approval.resolved"} and data.get("id"):
                    # Only this live worker channel supplies ordinary tool
                    # scopes. Never accept them from saved/display event data.
                    data = dict(data)
                    scope = data.pop('toolScope', None)
                    scopes = row.setdefault('approvalScopes', {})
                    scopes.pop(data['id'], None)
                    if data['type'] == 'approval.requested' and isinstance(scope, dict):
                        scopes[data['id']] = scope
                    await row["emit"](data["type"], {**data, "sessionId": sid})
                else:
                    if data.get('type') == 'execution.event' and isinstance(data.get('event'), dict):
                        data = {**data, 'event': dict(data['event'])}
                        if data['event'].get('lifecycle') == 'background' and data['event'].get('id'):
                            row.setdefault('backgroundCalls', set()).add(data['event']['id'])
                        for key in ('sessionId', 'rootSessionId'):
                            if data['event'].get(key) == row.get('runtime_id'):
                                data['event'][key] = sid
                    emitter = data.get("sessionId") or data.get("session_id") or row["runtime_id"]
                    root_emitter = data.get("rootSessionId") or data.get("root_session_id") or row["runtime_id"]
                    if emitter == row["runtime_id"] and root_emitter == row["runtime_id"]:
                        if data.get('type') == 'session.closed' and data.get('status') == 'paused':
                            row['paused_release'] = True
                            row['closing'] = True
                        if data.get("type") == "session.idle":
                            row["idle"] = True
                            row["idle_at"] = self.retention.clock()
                            self.retention.wake()
                        elif data.get('type') == 'session.naming.finished':
                            self.retention.wake()
                        elif data.get("type") in {"generation.started", "input.delivered"}:
                            row["idle"] = False
                    if data.get("type") == "input.delivered" and emitter == row["runtime_id"] and root_emitter == row["runtime_id"]:
                        row["inputId"] = data.get("input_id")
                    if (data.get("type", "").startswith(("input.", "steering.")) or data.get('type') == 'native.outcome_unknown') and (emitter != row["runtime_id"] or root_emitter != row["runtime_id"]):
                        continue  # Child input cannot mutate root admission provenance.
                    if data.get("type", "").startswith("generation.") or data.get("type") == "collaboration.checkpoint":
                        data = dict(data)
                        identity = data.get("sessionId") or data.get("session_id") or row["runtime_id"]
                        root = data.get("rootSessionId") or data.get("root_session_id") or row["runtime_id"]
                        data["sessionId"] = sid if identity == row["runtime_id"] else identity
                        data["rootSessionId"] = sid if root == row["runtime_id"] else root
                    normalized = normalize_event(data, sid, row["inputId"])
                    if (normalized and data.get('type') == 'session.closed'
                            and row.get('stop_reason') == 'stopped'):
                        normalized = ('runtime.status', {'sessionId': sid,
                            'status': 'stopped', 'event': 'session.closed'})
                    if normalized:
                        if row.get('runtimeOwnerId') and (normalized[0] in {'execution.event', 'runtime.generation', 'runtime.suspension'}
                                or normalized[0] == 'runtime.status' and (
                                    normalized[1].get('event') == 'input.delivered'
                                    or normalized[1].get('event') == 'session.ready'
                                    and emitter == row['runtime_id'] and root_emitter == row['runtime_id'])):
                            normalized[1]['runtimeOwnerId'] = row['runtimeOwnerId']
                        if normalized[0] == 'worker.updated' and not normalized[1].get('activityOnly'):
                            # Only lifecycle receipts on this process's pipe
                            # bind its native jobs/children. Progress and peer
                            # chats cannot acquire that execution ownership.
                            normalized[1]['runtimeOwnerId'] = row['runtimeOwnerId']
                        await row["emit"](*normalized)
            reader_phase = 'wait_exit'
            code = await _wait_worker(row)
            reader_exit = row['process'].returncode
            reader_phase = 'report_exit'
            if not row["closing"] and not reported_error:
                diagnostic = None
                error = f"Amplifier worker exited (code {code}). Work was not replayed."
                if not row["ready"].done():
                    # stdout can reach EOF before the separate stderr reader.
                    try:
                        await asyncio.wait_for(asyncio.shield(row["stderr_task"]), 1)
                    except (TimeoutError, OSError, ValueError):
                        pass
                    from .worker_diagnostics import save_startup_failure
                    diagnostic = await asyncio.to_thread(save_startup_failure, row, code)
                    if diagnostic:
                        error += f" Startup details were saved locally to {diagnostic}."
                await self._emit_best_effort(sid, row, "runtime.error", {"sessionId": sid, "error": error, "errorType": "WorkerExitedError" if row["ready"].done() else "RuntimeStartupError", "exitCode": code,
                    **({'phase': 'worker_startup'} if not row['ready'].done() else {}),
                    **({"diagnosticReceipt": diagnostic.name} if diagnostic else {})})
                if not row["ready"].done():
                    failure = RuntimeError(error)
                    if diagnostic:
                        failure.diagnostic_path = diagnostic
                    row["ready"].set_exception(failure)
            reader_phase = 'settle_execution'
            try:
                await self._execution_ended(sid, row, "stopped" if row["closing"] else "interrupted")
            except Exception:
                _LOG.warning('Failed to publish runtime.ended for dead worker %s', sid, exc_info=True)
            if (not row.get('executionEnded') and not row.get('closing')
                    and not row.get('paused_release') and not row.get('stop_task')
                    and not row.get('windows_owner')):
                await self._release_dead_row(sid, row)
        except asyncio.CancelledError as exc:
            from .worker_diagnostics import command_failure_facts
            reader_reason, reader_facts = 'cancelled', command_failure_facts(exc)
            reader_exit = row['process'].returncode
            raise
        except Exception as exc:
            _LOG.warning(
                'Worker %s reader failed during %s (%s, frame=%s)',
                sid, reader_phase, type(exc).__name__, reader_frame,
            )
            from .worker_diagnostics import command_failure_facts
            reader_reason, reader_facts = 'exception', command_failure_facts(exc)
            # Snapshot BEFORE containment cleanup. Its kill/exit must not be
            # presented as the original cause of the lost acknowledgement.
            reader_exit = row['process'].returncode
            cleanup_error = None
            if row.get('windows_owner'):
                # A malformed/oversized protocol cannot strand a live job after
                # its sole stdout reader has stopped. Failure retains the owner.
                reader_cleanup = 'unconfirmed'
                try:
                    await row['windows_owner'].close()
                    reader_cleanup = 'confirmed'
                except Exception as cleanup:
                    reader_cleanup = 'failed'
                    cleanup_error = cleanup
            elif row['process'].returncode is None:
                # POSIX workers own a new session/process group too. Once their
                # only event reader fails, no work on that pipe is observable.
                reader_cleanup = 'unconfirmed'
                try:
                    await _terminate_worker_process(row['process'])
                    reader_cleanup = 'confirmed'
                except Exception as cleanup:
                    reader_cleanup = 'failed'
                    cleanup_error = cleanup
            error = f'Amplifier worker communication failed ({type(exc).__name__}). Work was not replayed.'
            if cleanup_error is not None:
                platform = 'Windows' if row.get('windows_owner') else 'POSIX'
                error += f' {platform} worker cleanup is unconfirmed; ownership is retained.'
            if not row['closing'] and not row.get('startup_failure_reported'):
                await self._emit_best_effort(sid, row, 'runtime.error', {'sessionId':sid,'error':error,'errorType':'WorkerCommunicationError' if row['ready'].done() else 'RuntimeStartupError',
                    **({'phase': 'worker_startup'} if not row['ready'].done() else {})})
            if not row["ready"].done():
                row["ready"].set_exception(RuntimeError(error))
            if cleanup_error is not None:
                raise cleanup_error
            # A reader/publication failure can skip the normal EOF path even
            # after the exact process has exited. Settle its routing authority
            # through the same owner-bound event, and always release a
            # confirmed-dead worker even if event publication fails (e.g. ENOSPC).
            if row['process'].returncode is not None:
                try:
                    await self._execution_ended(sid, row, 'stopped' if row['closing'] else 'interrupted')
                except Exception:
                    _LOG.warning('Failed to publish runtime.ended for dead worker %s', sid, exc_info=True)
                if not row.get('windows_owner'):
                    await self._release_dead_row(sid, row)
        finally:
            try:
                await finish_owned(lines.close())
            finally:
                row.get('sendInputs', {}).clear()
                for future in row["pending"].values():
                    if not future.done():
                        error = (RuntimeHostClosingError() if row.get('stop_reason') == 'shutdown'
                                 else RuntimeError("Amplifier worker disconnected"))
                        error._runtime_failure_witness = {
                            'schema': 1, 'origin': 'reader_disconnect',
                            'factsStatus': 'not_applicable' if reader_reason == 'eof' else 'valid',
                            **reader_facts,
                            **({'workerFailure': worker_failure} if worker_failure is not None else {}),
                            'reader': {'reason': reader_reason, 'phase': reader_phase,
                                'frame': reader_frame, 'exitObserved': reader_exit is not None,
                                'exitCode': reader_exit if type(reader_exit) is int and
                                    -(2**31) <= reader_exit < 2**32 else None,
                                'closing': row.get('closing') is True,
                                'stopReason': (row['stop_reason'] if type(row.get('stop_reason')) is str
                                    and row['stop_reason'] in {'stopped', 'configuration', 'shutdown', 'retention', 'startup', 'update'}
                                    else 'none' if row.get('stop_reason') is None else 'other'),
                                'cleanup': reader_cleanup}}
                        future.set_exception(error)

    def _process_confirmed_dead(self, row):
        proc = row.get('process')
        if proc is None or proc.returncode is None:
            return False
        windows_owner = row.get('windows_owner')
        if windows_owner is None:
            return True
        return (isinstance(windows_owner, _WindowsWorkerOwner)
                and proc is windows_owner.process
                and windows_owner.result is not None
                and windows_owner.result.active_processes == 0
                and windows_owner.job.tree_empty
                and windows_owner.job.io_finalized)

    def _row_settling(self, row, *, settling=None):
        if row is None:
            return False
        if not self._process_confirmed_dead(row):
            return True
        stop_task = row.get('stop_task')
        if (stop_task is not None and not stop_task.done()
                and not (row is settling and stop_task is asyncio.current_task())):
            return True
        if any(not task.done() for task in row.get('bridge_tasks', ())):
            return True
        reader = row.get('reader')
        if reader is not None:
            return not reader.done()
        return not row.get('executionEnded')

    async def _emit_best_effort(self, sid, row, kind, payload):
        try:
            await row["emit"](kind, payload)
            return True
        except Exception:
            _LOG.warning('Failed to publish %s for dead worker %s', kind, sid, exc_info=True)
            return False

    async def _release_dead_row(self, sid, row, *, include_reader=False):
        current = asyncio.current_task()
        tasks = [task for task in (
            row.get('reader') if include_reader else None,
            row.get('stderr_task'),
            row.get('heartbeat'),
            *row.get('bridge_tasks', ()),
        ) if task is not None and task is not current]
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.workers.get(sid) is row:
            self.workers.pop(sid, None)
            if row.get('generation_lease'):
                row['generation_lease'].unlink(missing_ok=True)

    async def _execution_ended(self, sid, row, status):
        """Only confirmed process exit settles its native children/background calls."""
        if row.get("executionEnded"): return
        pause_proof = None
        if (row.get('paused_release') and row['process'].returncode == 0
                and row.get('stop_reason') != 'stopped'):
            from .execution_suspension import read
            saved = read(self.home or os.environ.get('AMPLIFIER_WEB_HOME', Path.home()/'.amplifier-unified'),
                         row.get('runtime_id') or sid)
            if (saved and saved['state'] == 'paused' and saved['runtime'] == row.get('execution_runtime')
                    and saved['interruptionRevision'] == row.get('start_session', {}).get('interruptionRevision', 0)):
                status = 'paused'
                pause_proof = saved
        if status == 'paused' and pause_proof is None:
            status = 'interrupted'
        shutdown = row.get('stop_reason') == 'shutdown'
        operations_released = bool(row.get('windows_owner')) and self._process_confirmed_dead(row)
        await row["emit"]("runtime.ended", {"sessionId": sid, "status": 'interrupted' if shutdown and status != 'paused' else status,
            **({'epoch': saved['epoch'], 'generation_id': (saved['envelope']['generation'] or {}).get('id'),
                'interruptionRevision': saved['interruptionRevision']} if status == 'paused' else {}),
            **({'runtimeOwnerId': row['runtimeOwnerId']} if row.get('runtimeOwnerId') else {}),
            **({'ownedOperationsReleased': True} if operations_released else {}),
            **({'reason': row['stop_reason']} if row.get('stop_reason') else {}),
            "backgroundCallIds": sorted(row.get("backgroundCalls", ()))})
        # The reader can be cancelled while delivery waits for the service
        # lock. Only successful delivery suppresses the stop-path retry.
        row["executionEnded"] = True

    async def _request(self, sid, op, *, guard=None, pre_admission_session=None, **args):
        row = self.workers.get(sid)
        if op == 'approval' and row and not row['ready'].done():
            # A module can ask for approval during initialization. start() owns
            # the admission lock until ready, so its answer must bypass that
            # lock. A starting worker is never eligible for idle retirement.
            return await self._request_unlocked(sid, op, **args)
        # The admission portion holds the same lock as retirement. Waiting for
        # replies does not: a tool control may itself await an approval/bridge.
        with measure(self, 'input.runtime.admit', session_id=sid) if op in {'send', 'retry'} else nullcontext():
            admitting = False
            try:
                async with self._admission(sid):
                    if guard is not None: guard()
                    if sid not in self.workers and sid in self._retired and op in {"send", "retry", "control", "resume"} and not (op == "control" and (args.get("operation", "").startswith(("operations.", "kernels.")))):
                        session, emit = self._retired[sid]
                        # Retirement can occur after preservation-aware preparation but
                        # before this control. Keep its original host guard and startup
                        # preservation; the native attempt still checks the old PID.
                        placement = op == 'control' and args.get('operation') == 'configuration.patchPlacement.bind'
                        await self._start_locked(session, emit, **({'guard': guard} if guard is not None else {}),
                            **({'preserve_configuration': True} if placement else {}))
                    # No suspension between this authority check and _admit's transport
                    # write. The callback is host-only and is never serialized.
                    if guard is not None: guard()
                    admitting = True
                    pending = await self._admit(sid, op, args)
            except asyncio.CancelledError:
                if (not admitting and pre_admission_session is not None
                        and not self._closed and not asyncio.current_task().cancelling()):
                    raise self._stopped_before_admission(pre_admission_session) from None
                raise
        with measure(self, 'input.runtime.ack', session_id=sid) if op in {'send', 'retry'} else nullcontext():
            return await self._reply(*pending, op=op, args=args)

    def _stopped_before_admission(self, session):
        """Classify a pre-admission cancellation without raising on fenced placement."""
        sid = session['id']
        if self._execution_state is not None:
            try:
                current = self._execution_state(sid)
            except Exception:
                current = None
            if (isinstance(current, dict)
                    and current.get('interruptionRevision', 0) != session.get('interruptionRevision', 0)):
                return RuntimePreparationStopped('Preparation was stopped before your message was sent.')
        row = self.workers.get(sid)
        preparation = self._preparations.get(sid)
        if ((row and row.get('stop_reason') == 'stopped')
                or (preparation and preparation.get('stop_reason') == 'stopped')):
            return RuntimePreparationStopped('Preparation was stopped before your message was sent.')
        return RuntimeStartupError('Runtime preparation was cancelled before input admission.')

    def _check_input_interruption(self, session):
        current = self._check_execution(session['id'], session)
        if current is not None and current.get('interruptionRevision', 0) != session.get('interruptionRevision', 0):
            raise RuntimePreparationStopped('This input was stopped before admission. Nothing was sent.')

    async def _start_and_request_input(self, session, emit, op, *, start_guard, extra_guard=None, fork_choice=None, **arguments):
        sid = session['id']
        try:
            prepared_guard = await self._start_for_input(
                session, emit, admission_check=start_guard,
                **({'fork_choice': fork_choice} if fork_choice else {}),
            )
        except asyncio.CancelledError:
            if not self._closed and not asyncio.current_task().cancelling():
                raise self._stopped_before_admission(session) from None
            raise
        if fork_choice and fork_choice.get('connection'):
            arguments['applied_fork_choice'] = fork_choice
        def request_guard():
            start_guard()
            if prepared_guard:
                prepared_guard()
            if extra_guard:
                extra_guard()
        return await self._request(sid, op, guard=request_guard, pre_admission_session=session, **arguments)

    async def _request_unlocked(self, sid, op, **args):
        return await self._reply(*await self._admit(sid, op, args), op=op, args=args)

    async def _admit(self, sid, op, args, *, passive=False):
        if self._closed:
            raise RuntimeHostClosingError()
        if passive and not (op == 'dependencies' and args == {'contextMaintenance': True}
                            or op == 'control' and args.get('operation') == 'context.recovery.status'):
            raise ValueError('Passive admission is limited to context maintenance and recovery metadata.')
        # Handoff holds this same admission lock while releasing its writer.
        # The host fence persists until the durable execution-state commit, so
        # queued controls cannot resurrect the old checkout in the gap.
        safe = op in {'approval', 'coordination.approval', 'worker.stop', 'retire', 'dependencies', 'handoff.boundary'} or (
            op == 'control' and args.get('operation') in {
                'operations.cancel', 'kernels.interrupt', 'kernels.close',
                'task.pause', 'task.block', 'task.complete',
            }
        )
        # The passive read has no execution authority and must not materialize
        # saved placement/handoff records through the ordinary effect guard.
        execution = None if passive else self._check_execution(sid, allow_fenced=safe)
        row = self.workers.get(sid)
        if not row or row["process"].returncode is not None:
            if op in {"send", "retry"}:
                raise RuntimeStartupError(
                    "The conversation worker stopped before accepting your message. "
                    "This attempt did not send your message."
                )
            raise RuntimeError("Session is not running")
        if op in {"send", "retry", "resume", "worker.message", "worker.steer"} or (
                op == "control" and args.get("operation") in INPUT_CONTROLS | {"tool.invoke"}):
            self._check_mcp_attachment(sid, row)
        peer_admission = None
        if op == 'control' and args.get('operation') in {
                'coordination.submit', 'coordination.deliver', 'coordination.steer'}:
            peer_admission = args.get('arguments')
            if (not isinstance(peer_admission, dict)
                    or not isinstance(peer_admission.get('inputId'), str) or not peer_admission['inputId']):
                raise ValueError('Peer admission requires an exact input identity.')
        if (op == 'control' and args.get('arguments', {}).get('integrationId') is not None
                and row.get('integrationValidation') != 'admission-v1'):
            raise RuntimeError('The current worker has not confirmed integration admission support.')
        if row.get('preparation_error') and op in {'send', 'retry', 'resume', 'control'}:
            raise row['preparation_error']
        identity = str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        row["pending"][identity] = future
        if op == 'send':
            row.setdefault('sendInputs', {})[identity] = args['input_id']
        # A caller timing out or disconnecting does not cancel work already
        # handed to the worker. Keep it busy until the reply or process exit.
        row["inflight"].add(identity)
        # In-flight receipt ownership protects admission. Only actual native
        # delivery/generation changes the idle hint: duplicates and no-op
        # controls need not wake the loop or emit another session.idle.
        try:
            # Capture host authority at admission, before execution can emit a
            # generation. Event arrival must never recapture a later Stop epoch.
            interruption = (execution or row.get('start_session', {})).get('interruptionRevision', 0)
            if peer_admission is not None:
                row.setdefault('sendInputs', {})[identity] = {
                    'inputId': peer_admission['inputId'], 'interruptionRevision': interruption,
                    'targetGenerationId': peer_admission.get('targetGenerationId')}
            await self._write(row, {"op": op, "id": identity, **args,
                                   "interruptionRevision": interruption})
        except (ValueError, TypeError):
            row["inflight"].discard(identity)
            row["pending"].pop(identity, None)
            row.get('sendInputs', {}).pop(identity, None)
            raise
        except BaseException as exc:
            if passive:
                # This exact metadata-only request cannot own work. A partial
                # read write must not fence retirement after its caller leaves.
                row["inflight"].discard(identity)
                row["pending"].pop(identity, None)
                future.cancel()
                raise
            # A partial transport write has an unknown outcome. Keep the
            # in-flight fence until its reply or process exit, just like timeout.
            if op in {'retire', 'handoff.boundary'} and isinstance(exc, Exception):
                # A partial lifecycle write can still get a late reply. Its
                # original owner keeps the future until that reply or exit.
                return row, identity, future
            row["pending"].pop(identity, None)
            raise
        return row, identity, future

    async def _reply(self, row, identity, future, *, op, args):
        try:
            timeout = 75 if op == "control" and args.get("operation") == "memory.consolidate" else None if op in {"retire", "handoff.boundary"} or op == "control" and args.get("operation") == "history.edit" else 180 if op == "control" and args.get("operation") in {"bundle.preview", "bundle.prepare"} else 600 if op == "control" and args.get("operation") == "tool.invoke" else 150 if op == "control" and args.get("operation") in {"configuration.providerModels","configuration.providerTest"} else 30
            if op == "coordination.approval":
                # The worker expires the human decision after 50 seconds.
                timeout = 55
            try:
                return await asyncio.wait_for(future, timeout)
            except TimeoutError as exc:
                raise RuntimeOperationPending(op) from exc
        finally:
            row["pending"].pop(identity, None)

    async def prewarm(self, session, emit):
        if self._closed or not self.retention.settings["max_warm_workers"] or not self.retention.settings["idle_timeout_hours"]:
            return
        # Repeated explicit preparation neither restarts a loaded owner nor
        # extends its idle lifetime. Reads never call this explicit operation.
        if self.workers.get(session["id"], {}).get("process") is not None:
            row = self.workers[session["id"]]
            if row["process"].returncode is None:
                return
        async with self.retention.background:
            # Policy or another admission may have changed while this startup
            # waited behind other background preparations.
            if self._closed or not self.retention.settings["max_warm_workers"] or not self.retention.settings["idle_timeout_hours"]:
                return
            row = self.workers.get(session["id"])
            if row and row["process"].returncode is None:
                return
            await self.start(session, emit)

    async def send(self, session, text, input_id, emit, *, admission_check=None):
        update_gate = getattr(self, 'update_input_gate', lambda *args, **kwargs: None)
        def current_input():
            self._check_input_interruption(session)
            if admission_check:
                admission_check()
            update_gate(session['id'], input_id)
        current_input()
        def message_guard():
            current_message = next((m for m in session.get('messages', []) if m.get('inputId') == input_id), {})
            getattr(self, 'update_message_guard', lambda sid, message: None)(session['id'], current_message)
        def start_guard():
            current_input()
            update_gate(session['id'], input_id, new_turn=True)
        message = next((m for m in session.get("messages", []) if m.get("inputId") == input_id), {})
        arguments = dict(text=text, input_id=input_id,
            reply_context=message.get("replyTo"),
            context_binding=session.get('surfaceInputs', {}).get(input_id, {'clientId': None, 'targets': []}),
            attachments=message.get("attachments", []))
        with self._admitting_input(session['id']):
            if message.get('queuedTurnOnly'):
                def idle_guard():
                    start_guard()
                    current = self._check_execution(session['id'], session)
                    if current is not None and current.get('activeGenerationId'):
                        raise QueuedTurnDeferred()
                try:
                    idle_guard()
                    return await self._start_and_request_input(
                        session, emit, 'send', start_guard=idle_guard, extra_guard=message_guard,
                        idle_only=True, **arguments)
                except QueuedTurnDeferred:
                    return {'accepted': False, 'effect': 'none', 'queueDeferred': True}
            if message.get('recoveryAllowance') is not None:
                if (message.get('inputOrigin') not in {'ui', 'user'} or message.get('role') != 'user'
                        or message.get('handoffOrigin') or message.get('steering') or message.get('updateAdmission')
                        or session.get('pendingModelSelection') or session.get('pendingBundleSelection')):
                    raise RuntimeStartupError('This recovery allowance requires a new ordinary message from this chat.')
                arguments['recovery_allowance'] = message['recoveryAllowance']
            if message.get('recoveryAllowance') is None:
                # Every ordinary follow-up belongs with work already in progress.
                # Ask the actual owner before checking future configuration stamps;
                # the display snapshot may lag a continuing or newly finished turn.
                # An idle owner declines without effects so normal preparation can
                # apply the latest settings. Recovery allowances still need that
                # preparation path even when a worker exists.
                pending = None
                entered = False
                try:
                    async with self._admission(session['id'], pre_input_start=True):
                        entered = True
                        current_input()
                        message_guard()
                        row = self.workers.get(session['id'])
                        if (row and row['process'].returncode is None and not row.get('closing')
                                and row['ready'].done() and not row['ready'].cancelled() and not row['ready'].exception()):
                            pending = await self._admit(session['id'], 'send',
                                {**arguments, 'configuration_if_idle': True})
                except asyncio.CancelledError:
                    if not entered and not self._closed and not asyncio.current_task().cancelling():
                        raise self._stopped_before_admission(session) from None
                    raise
                if pending is not None:
                    result = await self._reply(*pending, op='send', args=arguments)
                    if not (isinstance(result, dict) and result.get('accepted') is False
                            and result.get('effect') == 'none' and result.get('configurationRequired') is True):
                        return result  # Accepted/unknown/failed input is never resubmitted.
            if session.get('fileAccessPending'):
                raise RuntimeStartupError('File permissions are awaiting application. No input was sent.')
            start_guard()
            from .next_message_configuration import saved_fork_choice
            fork_choice = saved_fork_choice(session, message)
            return await self._start_and_request_input(
                session, emit, "send", start_guard=start_guard, extra_guard=message_guard,
                fork_choice=fork_choice, **arguments)

    async def steer(self, session, text, input_id, emit):
        """Target the existing worker only; steering can never start a worker."""
        from .message_delivery import find_message
        message = find_message(session, input_id)
        sid = session['id']
        args = {'operation': 'conversation.steer', 'arguments': {
            'text': text, 'inputId': input_id,
            'targetGenerationId': message['steering']['generationId'],
            'reply_context': message.get('replyTo'), 'attachments': message.get('attachments', []),
            'context_binding': session.get('surfaceInputs', {}).get(input_id, {'clientId': None, 'targets': []})}}
        async with self._admission(sid):
            row = self.workers.get(sid)
            if self._closed or not row or row['process'].returncode is not None or row.get('closing'):
                return {'accepted': False, 'reason': 'The run is no longer available for steering.'}
            self._check_execution(sid, session)
            pending = await self._admit(sid, 'control', args)
        return await self._reply(*pending, op='control', args=args)

    async def collaboration_input(self, session, arguments, guard, emit):
        """Explicit idle start plus guarded ordinary native admission."""
        update_gate = getattr(self, 'update_input_gate', lambda: None)
        try:
            update_gate()
        except UpdateDeferred:
            return {"accepted": False, "effect": "none", "waitingForUpdate": True}
        reason = guard()
        if reason:
            return {"accepted": False, "reason": reason}
        with self._admitting_input(session["id"]):
            if arguments.get('automaticDelivery') is True:
                # Like an ordinary follow-up, automatic peer guidance first belongs
                # to the running owner and its mounted settings. Only the native
                # idle refusal permits preparation with future settings. Cached
                # status/generation hints cannot decide this boundary.
                pending = None
                args = {'operation': 'coordination.deliver', 'arguments': arguments,
                        'configuration_if_idle': True}
                async with self._admission(session['id'], pre_input_start=True):
                    try:
                        update_gate()
                    except UpdateDeferred:
                        return {"accepted": False, "effect": "none", "waitingForUpdate": True}
                    reason = guard()
                    if reason:
                        return {"accepted": False, "effect": "none", "reason": reason}
                    row = self.workers.get(session['id'])
                    if (row and row['process'].returncode is None and not row.get('closing')
                            and row['ready'].done() and not row['ready'].cancelled() and not row['ready'].exception()):
                        self._check_execution(session['id'], session)
                        pending = await self._admit(session['id'], 'control', args)
                if pending is not None:
                    result = await self._reply(*pending, op='control', args=args)
                    if not (isinstance(result, dict) and result.get('accepted') is False
                            and result.get('effect') == 'none' and result.get('configurationRequired') is True):
                        return result  # Accepted, held and unknown inputs never replay.
                    try:
                        update_gate()
                    except UpdateDeferred:
                        return {"accepted": False, "effect": "none", "waitingForUpdate": True}
                    reason = guard()
                    if reason:
                        return {"accepted": False, "effect": "none", "reason": reason}
            try:
                configuration_guard = await self._start_for_input(session, emit)
            except (RuntimeStartupError, SessionInUseError, asyncio.CancelledError) as exc:
                # Positive evidence from this attempt's pre-admission boundary.
                # This is never inferred from worker-row absence after restart.
                if isinstance(exc, asyncio.CancelledError) and asyncio.current_task().cancelling():
                    raise RuntimePreparationCancelled("Preparation cancelled before input admission.") from exc
                return {"accepted": False, "delivery": "not_sent",
                        "reason": str(exc) or "Preparation cancelled before input admission."}
            async with self._admission(session["id"]):
                try:
                    update_gate()
                except UpdateDeferred:
                    return {"accepted": False, "effect": "none", "waitingForUpdate": True}
                reason = guard()
                if reason:
                    return {"accepted": False, "reason": reason}
                if configuration_guard:
                    configuration_guard()
                row = self.workers.get(session["id"])
                if not row or row["process"].returncode is not None:
                    return {"accepted": False, "delivery": "not_sent",
                            "reason": "The recipient worker stopped before accepting the message."}
                operation = "coordination.deliver" if arguments.get("automaticDelivery") is True else "coordination.submit"
                args = {"operation": operation, "arguments": arguments}
                pending = await self._admit(session["id"], "control", args)
            return await self._reply(*pending, op="control", args=args)

    async def collaboration_steer(self, session, arguments, guard, emit):
        """Guard an existing owner's exact generation; never start an idle turn."""
        reason = guard()
        if reason:
            return {"accepted": False, "effect": "none", "reason": reason}
        sid = session["id"]
        async with self._admission(sid):
            reason = guard()
            if reason:
                return {"accepted": False, "effect": "none", "reason": reason}
            row = self.workers.get(sid)
            if self._closed or not row or row["process"].returncode is not None or row.get("closing"):
                return {"accepted": False, "supported": False, "effect": "none",
                        "reason": "No live recipient runtime is available for anchored steering."}
            self._check_execution(sid, session)
            args = {"operation": "coordination.steer", "arguments": arguments}
            pending = await self._admit(sid, "control", args)
        return await self._reply(*pending, op="control", args=args)

    async def collaboration_approval(self, session_id, prompt, approval_id=None):
        """Ask once through the existing approval UI without a mutation lock."""
        # The host validates retained human source/generation before and after
        # this decision. This transport grants no local scope or authority.
        return await self._request_unlocked(session_id, "coordination.approval", prompt=prompt,
            **({"approval_id": approval_id} if approval_id else {}))

    @measured('input.runtime.prepare', session=True)
    async def _start_for_input(self, session, emit, *, admission_check=None, fork_choice=None):
        try:
            guard = None
            captured_revision = session.get('nextMessageRevision', 0)
            saved_binding = session.get('modelConnectionKey')
            # Derive from the whole record; the prepared projection omits history.
            from .new_chat import establish_inherited
            establish_inherited(self.home, session)
            if self._input_configuration and (session.get('nextMessageRevision') or session.get('modelConnectionKey')):
                if self._closed:
                    raise RuntimeHostClosingError()
                sid = session['id']
                self._check_preparation_cleanup(sid)
                if sid in self._preparations:
                    raise RuntimeStartupError('Conversation preparation is already in progress. No input was sent.')
                preparation = {'stopped': self._closed, 'shutdown': self._closed,
                               'input_configuration': True,
                               'runtimeOwnerId': str(uuid.uuid4()),
                               'task': asyncio.create_task(self._input_configuration(session))}
                self._preparations[sid] = preparation
                try:
                    session, guard = await preparation['task']
                    if preparation['stopped']:
                        raise _preparation_stop_error(preparation, 'This preparation was stopped. No input was sent.')
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling() or not preparation['stopped']:
                        raise
                    raise _preparation_stop_error(
                        preparation, 'This preparation was stopped. No input was sent.'
                    ) from None
                except Exception as exc:
                    from .worker_diagnostics import _startup_exception_facts
                    # Capture the original preparation error, not its public
                    # wrapper. No message/traceback/arguments cross this boundary.
                    failure = exc if isinstance(exc, RuntimeStartupError) else RuntimeStartupError(
                        'Next message preparation failed. No input was sent.')
                    failure.startupAttemptId = preparation['runtimeOwnerId']
                    failure.startupFailureFacts = _startup_exception_facts(exc.__cause__ or exc)
                    if failure is exc:
                        raise
                    raise failure from exc
                finally:
                    if self._preparations.get(sid) is preparation:
                        self._preparations.pop(sid)
            configuration_guard = guard
            if admission_check:
                def guard():
                    admission_check()
                    if configuration_guard:
                        configuration_guard()
                guard()
            requested=session.get('pendingModelSelection')
            guarded = {'guard': guard} if guard else {}
            await self.start({**session,**({'selection':requested,'replaceSavedSelection':True} if requested else {})}, emit, **guarded)
            if session.get('modelConnectionKey') and (requested or session.get('selection')):
                try:
                    await self.control(session['id'],'provider.verifyConnection',{
                        'instance':(requested or session['selection'])['instance'],
                        'expectedConnectionKey':session['modelConnectionKey']
                    }, **guarded)
                    if (fork_choice and configuration_guard and not requested
                            and fork_choice['selection'] == session.get('selection')):
                        # Bind the resolved key, including a verified historical key migration.
                        # The worker compares its native controls again on actual Send admission.
                        fork_choice['connection'] = session['modelConnectionKey']
                except (SessionInUseError, RuntimeStartupError, RuntimeHostClosingError, UpdateDeferred):
                    raise
                except Exception as exc:
                    raise RuntimeStartupError(
                        'This attempt could not verify the chat’s saved connection. No input was sent.') from exc
            if requested:
                await self.control(session['id'],'provider.select',{
                    **requested, **({'expectedConnectionKey':session['modelConnectionKey']} if session.get('modelConnectionKey') else {})
                }, **guarded)
            adopted_binding = saved_binding and saved_binding != session.get('modelConnectionKey')
            if configuration_guard and (captured_revision or adopted_binding):
                guard()
                await emit('runtime.nextMessageApplied', {'sessionId': session['id'],
                    'revision': captured_revision, 'bundle': session.get('bundle'), 'selection': requested,
                    **({'bindingTransition': {'previous': saved_binding, 'current': session['modelConnectionKey'],
                        'instance': (requested or session['selection'])['instance']},
                        'bindingOnly': not captured_revision} if adopted_binding else {})})
            elif requested:
                await emit('runtime.modelSelectionApplied',{'sessionId':session['id'],'selection':requested})
            return guard
        except (SessionInUseError, RuntimeStartupError, RuntimeHostClosingError, UpdateDeferred):
            raise
        except Exception as exc:
            failure = RuntimeStartupError('The conversation worker could not start. This attempt did not send your message.')
            if getattr(exc, 'diagnostic_path', None) is not None:
                failure.diagnostic_path = exc.diagnostic_path
            from .session_health import startup_failure_details
            for key, value in startup_failure_details(vars(exc)).items():
                setattr(failure, key, value)
            from .module_failures import ConfiguredModuleError
            if isinstance(exc, ConfiguredModuleError):
                failure.failures = exc.failures
            elif isinstance(exc, OSError) and not getattr(failure, 'startupFailureFacts', None):
                from .worker_diagnostics import _startup_exception_facts
                failure.startupAttemptId = str(uuid.uuid4())
                failure.startupFailureFacts = _startup_exception_facts(exc)
            raise failure from exc

    async def delivery(self, session, input_id):
        """Inspect existing evidence; never start a worker or submit an input."""
        row = self.workers.get(session['id'])
        if row and row['process'].returncode is None and row['ready'].done():
            try:
                result = await self._request(session['id'], 'delivery', input_id=input_id)
                if result.get('delivery') == 'accepted':
                    return 'accepted'
            except (RuntimeError, TimeoutError, OSError):
                pass  # A worker may have retired; still inspect its saved evidence.
        from .message_delivery import saved_delivery
        return await asyncio.to_thread(saved_delivery, session, input_id)

    async def retry(self, session, text, input_id, emit, *, admission_check=None):
        def retry_admission():
            self._check_input_interruption(session)
            if admission_check:
                admission_check()
            if update_gate := getattr(self, 'update_input_gate', None):
                update_gate(session['id'], input_id)
        retry_admission()
        message = next((m for m in session.get('messages', []) if m.get('inputId') == input_id), {})
        with self._admitting_input(session['id']):
            return await self._start_and_request_input(
                session, emit, 'retry', start_guard=retry_admission, text=text, input_id=input_id,
                reply_context=message.get('replyTo'),
                context_binding=session.get('surfaceInputs', {}).get(input_id, {'clientId': None, 'targets': []}),
                attachments=message.get('attachments', []))

    async def takeover(self, session, emit, expected_owner=None, timeout=30):
        """One deliberate request; a competing successor is never asked to yield."""
        if _WINDOWS:
            raise RuntimeError('Session handoff is unavailable on Windows. Stop the current owner before opening here.')
        from amplifier_foundation.session import SharedSessionStore, request_release
        row = self.workers.get(session['id'])
        if row and row.get('yielding'):
            raise RuntimeError('The owner has not finished safe shutdown. Ownership is retained.')
        if row and row.get('yielded'):
            await self.stop(session['id'])
        try:
            await self.start(session, emit)
            await self._request(session['id'], 'resume')
            return
        except SessionInUseError as busy:
            if expected_owner and expected_owner.get('acquisition_id') != busy.owner.get('acquisition_id'):
                raise
            store = SharedSessionStore(session['workspace'],
                native_execution_id(session) or session['id'])
            result = await request_release(store, expected_owner=busy.owner, request_id=uuid.uuid4().hex,
                requester_app='Amplifier', timeout=timeout)
            # Attempt the real acquisition even if the final reply was lost.
            try:
                await self.start(session, emit)
                await self._request(session['id'], 'resume')
            except SessionInUseError as current:
                current.args = (f'Takeover did not complete ({result.status}). {result.message} {current}',)
                raise current from None

    async def handoff_boundary(self, session_id, request_id, *, cancel=False, receipt=None, update=False, configuration=False):
        """One original boundary reply owner, even after a caller stops waiting."""
        row = self.workers.get(session_id)
        expected = (receipt or {}).get('configurationWait') if configuration else (receipt or {}).get('updateWait')
        def guard():
            current = self.workers.get(session_id)
            if current is not row:
                raise ValueError('The original boundary worker changed; its request was not recreated.')
            if expected and (not current or current.get('runtimeOwnerId') != expected['owner']):
                raise ValueError('The requesting runtime owner changed before its update boundary.')
            if ((receipt or {}).get('boundaryOwner') and current is not None
                    and current.get('runtimeOwnerId') != receipt['boundaryOwner']):
                raise ValueError('The original checkout worker changed; its boundary was not recreated.')
        guard()
        if row is None:
            return {'ready': True, 'waitingFor': [], 'continuationAllowed': False,
                    **({'cancelled': True} if cancel else {})}
        if row['process'].returncode is not None:
            if cancel:
                return {'cancelled': True}
            raise RuntimeError('The old worker exited before confirming its saved boundary.')
        waits = row.setdefault('boundary_waits', {})
        key = request_id
        waiting = waits.get(key)
        if waiting is None:
            waiting = {'cancel': cancel}
            waits[key] = waiting
            async def observe():
                result = await self._request(session_id, 'handoff.boundary', request_id=request_id,
                    cancel=cancel, receipt=receipt, guard=guard,
                    **({'update': True} if update else {}), **({'configuration': True} if configuration else {}))
                # Cancellation is ordered after the original marker/checkpoint.
                # A late arm can never arrive after its acknowledged removal.
                if not cancel and waiting['cancel']:
                    result = await self._request(session_id, 'handoff.boundary', request_id=request_id,
                        cancel=True, guard=guard)
                return result
            waiting['task'] = asyncio.create_task(observe())
            # Retrieve failures after a disconnected waiter without losing them:
            # the exact next observation still consumes this task's result.
            waiting['task'].add_done_callback(lambda done: None if done.cancelled() else done.exception())
        elif cancel:
            waiting['cancel'] = True
            if waiting['task'].done() and not waiting['task'].cancelled():
                try:
                    cancelled = waiting['task'].result().get('cancelled')
                except Exception:
                    cancelled = False
                if not cancelled:
                    # Consume the original reply before ordering its removal.
                    waits.pop(key)
                    return await self.handoff_boundary(session_id, request_id, cancel=True, receipt=receipt,
                                                       update=update, configuration=configuration)
        try:
            result = await asyncio.wait_for(asyncio.shield(waiting['task']), self.boundary_reply_timeout)
        except TimeoutError:
            return {'ready': False, 'waitingFor': ['boundary-reply'], 'requestPending': True}
        if waits.get(key) is waiting:
            waits.pop(key)
        if waiting['cancel'] and not cancel:
            return {'ready': False, 'waitingFor': ['cancelled'], 'cancelled': True}
        return result

    def boundary_cleanup(self, session_id, request_id, owner):
        """Observe an exact retained removal reply; never send another request."""
        row = self.workers.get(session_id)
        if not owner or not row or row.get('runtimeOwnerId') != owner:
            return None
        waiting = row.get('boundary_waits', {}).get(request_id)
        if not waiting or not waiting['cancel'] or not waiting['task'].done() or waiting['task'].cancelled():
            return None
        try:
            if waiting['task'].result().get('cancelled') is True:
                return {'boundaryId': request_id, 'runtimeOwnerId': owner, 'markerRemoved': True,
                        'inputsReplayed': False}
        except Exception:
            pass
        return None

    @contextmanager
    def stopped_boundary(self, session, *, allow_fenced=False, retained_workspace=False):
        """Hold existing native ownership while proving a stopped root is absent.

        Called under the service mutation lock. This non-awaiting inspection
        neither starts nor stops workers, and never requests another owner yield.
        The lease remains held through the caller's durable recovery commit.
        Retained operation identities may name a deleted canonical workspace;
        checking their existing ownership never recreates or executes there.
        """
        from amplifier_foundation.session import SharedSessionStore
        sid = session['id']
        self._check_execution(sid, session, allow_fenced=allow_fenced)
        row = self.workers.get(sid)
        lock = self._locks.get(sid)
        if self._closed or sid in self._preparations or (lock and lock.locked()) or self._row_settling(row):
            raise RuntimeError('Wait for this chat and its workers to settle before continuing.')
        native = native_execution_id(session) or sid
        store = (SharedSessionStore.from_identity({'version': 1,
                    'workspace': session['workspace'], 'sessionId': native})
                 if retained_workspace else SharedSessionStore(session['workspace'], native))
        held = store.acquire(app='amplifier-unified-stop-recovery')
        try:
            from .host_identity import local_host_identity
            yield {'sessionId': sid, 'nativeSessionId': store.session_id,
                   'executionHost': local_host_identity(),
                   'executionRevision': session.get('executionRevision', 0),
                   'interruptionRevision': session.get('interruptionRevision', 0),
                   'observedAt': time.time(), 'workerAbsent': True,
                   'ownershipAcquisitionId': held.owner['acquisition_id'],
                   'effectsRolledBack': False, 'inputsReplayed': False}
        finally:
            held.release()

    async def quiesce_for_handoff(self, session, request_id, *, transfer_destination=None, guard=None):
        """Save and release a known local writer before moving execution cwd."""
        if _WINDOWS:
            raise RuntimeError('Session handoff and transfer fencing are unavailable on Windows; no ownership was changed.')
        from amplifier_foundation.session import SharedSessionStore, SessionBusyError, request_release
        sid = session['id']
        store = SharedSessionStore(session['workspace'], native_execution_id(session) or sid)
        async with self._admission(sid):
            if guard is not None: guard()
            row = self.workers.get(sid)
            released_owner = None
            try:
                held = await asyncio.to_thread(store.acquire, app='amplifier-unified-handoff')
            except SessionBusyError as busy:
                if guard is not None: guard()
                writer = row.get('native_writer') if row else None
                if (self.workers.get(sid) is not row or not writer or row['process'].returncode is not None
                        or writer.get('pid') != row.get('native_worker_pid')
                        or any(busy.owner.get(key) != writer.get(key) for key in
                               ('hostname', 'app', 'pid', 'acquisition_id'))):
                    # No release request, Stop or placement mutation occurred.
                    # Later failures must remain uncertain, even if they also
                    # report a busy writer after the release boundary.
                    raise HandoffNotStartedError(busy.owner) from None
                released_owner = {key: busy.owner[key] for key in ('hostname', 'app', 'pid', 'acquisition_id') if key in busy.owner}
                # Foundation binds this label into the request's retry identity.
                # Keep the wire value; ownership.py renders its product name.
                result = await request_release(store, expected_owner=busy.owner, request_id=request_id, requester_app='Unified checkout handoff', timeout=30)
                if result.status != 'released':
                    raise RuntimeError(f'Checkout handoff could not confirm saved writer release ({result.status}). {result.message}')
                held = await asyncio.to_thread(store.acquire, app='amplifier-unified-handoff')
            try:
                # A released worker cannot write while this proof handle is held.
                # Return the positive release proof even if task/Stop authority
                # changed during release. The placement owner retains it before
                # suppressing the unperformed move; it is not a no-effect error.
                await self.stop(sid)
                from .host_identity import local_host_identity, require_local_host
                owner = held.owner
                require_local_host(owner.get('hostname'))
                if transfer_destination is not None:
                    if not hasattr(held, 'fence_transfer'):
                        raise ValueError('This runtime needs Foundation durable transfer fencing before task export')
                    held.fence_transfer(request_id, transfer_destination, role='source')
                    return {'quiesced': True, 'transferFenced': True, 'nativeSessionId': store.session_id,
                            'effectsRolledBack': False, 'inputsReplayed': False}
                return {'quiesced': True, 'executionHost': local_host_identity(), 'releasedOwner': released_owner, 'releaseOwner': {key: owner[key] for key in ('hostname', 'app', 'pid', 'acquisition_id') if key in owner}, 'nativeSessionId': store.session_id, 'historyHome': session['workspace'], 'effectsRolledBack': False, 'inputsReplayed': False}
            finally:
                await asyncio.to_thread(held.release)

    def approval_scope(self, session_id, approval_id):
        row = self.workers.get(session_id)
        if (not row or row.get('closing') or row.get('yielding') or row.get('yielded')
                or row['process'].returncode is not None):
            return None
        return copy.deepcopy(row.get('approvalScopes', {}).get(approval_id))

    async def approval(self, session_id, approval_id, decision, comment=None, expected_scope=None):
        return await self._request(session_id, "approval", approval_id=approval_id, decision=decision,
                                   **({"comment": comment} if comment else {}),
                                   **({"expected_scope": expected_scope} if expected_scope is not None else {}))

    async def scheduled_input(self, session_id, arguments, guard):
        """Internal authorized schedule handoff using ordinary worker admission."""
        async with self._admission(session_id):
            if session_id not in self.workers and session_id in self._retired:
                session, emit = self._retired[session_id]
                await self._start_locked(session, emit)
            reason = guard()
            if reason:
                return {"accepted": False, "reason": reason}
            args = {"operation": "schedule.submit", "arguments": arguments}
            pending = await self._admit(session_id, "control", args)
        return await self._reply(*pending, op="control", args=args)

    def observation_available(self, session_id):
        return session_id in self.workers or session_id in self._retired

    async def observation_input(self, session_id, arguments, guard):
        """Typed one-shot outbox handoff. No foreground preparation until terminal."""
        async with self._admission(session_id):
            reason = guard()
            if reason: return {"accepted": False, "reason": reason}
            if session_id not in self.workers and session_id in self._retired:
                session, emit = self._retired[session_id]
                await self._start_locked(session, emit)
            reason = guard()
            if reason: return {"accepted": False, "reason": reason}
            args = {"operation": "observation.submit", "arguments": arguments}
            pending = await self._admit(session_id, "control", args)
        return await self._reply(*pending, op="control", args=args)

    async def control(self, session_id, operation, arguments=None, *, guard=None):
        if operation == 'execution.status' and session_id not in self.workers and session_id in self._retired:
            return self.execution_status(self._retired[session_id][0])
        result = await self._request(session_id, "control", operation=operation, arguments=arguments or {},
            **({'guard': guard} if guard is not None else {}))
        if operation == 'execution.release':
            row = self.workers.get(session_id)
            if row:
                await asyncio.shield(row['reader'])
                if (not row.get('paused_release') or row['process'].returncode != 0
                        or row.get('stop_reason') == 'stopped'):
                    raise RuntimeError('The paused process release was not confirmed')
                owner = row.get('windows_owner')
                if owner is not None:
                    await owner.wait()
                await asyncio.gather(row['stderr_task'], return_exceptions=True)
                await asyncio.gather(*row.get('bridge_tasks', ()), return_exceptions=False)
                row['heartbeat'].cancel()
                await asyncio.gather(row['heartbeat'], return_exceptions=True)
                if self.workers.get(session_id) is row:
                    from .execution_suspension import read
                    saved = read(self.home or os.environ.get('AMPLIFIER_WEB_HOME', Path.home()/'.amplifier-unified'),
                                 row['runtime_id'])
                    if (row.get('stop_reason') == 'stopped' or not saved or saved['state'] != 'paused'
                            or saved['epoch'] != (arguments or {}).get('epoch')
                            or saved['runtime'] != row.get('execution_runtime')):
                        raise RuntimeError('The saved execution changed during process release')
                    self.workers.pop(session_id)
                    if row.get('generation_lease'):
                        row['generation_lease'].unlink(missing_ok=True)
                    self._retired[session_id] = (row['start_session'], row['emit'])
                    result = {**result, 'released': True}
                else:
                    raise RuntimeError('The paused process owner changed during release')
        return result

    async def resume_planned(self, session, emit, epoch, *, guard=None):
        """Explicit healthy-handoff admission by this instance's existing owner.

        No timer or ordinary host start calls this. The handoff owner supplies
        its exact epoch only after replacement or pre-effect withdrawal proof.
        """
        from .execution_suspension import read
        from .host.config import app_home
        identity = native_execution_id(session) or session['id']
        saved = read(self.home or app_home(), identity)
        if not saved or saved['state'] in {'completed', 'cancelled'}:
            return {'resumed': False, 'state': saved['state'] if saved else 'absent'}
        if (saved['state'] != 'paused' or saved['epoch'] != epoch
                or saved.get('resumeAfterHandoff') is not True
                or saved['interruptionRevision'] != session.get('interruptionRevision', 0)):
            raise RuntimeError('The planned execution resume is unconfirmed or was canceled')
        if guard is not None:
            guard()
        await self.start(session, emit, guard=guard, preserve_configuration=True)
        return await self.control(session['id'], 'execution.resume', {'epoch': epoch, 'planned': True}, guard=guard)

    def execution_status(self, session):
        """Read this instance's durable disposition without remount or input."""
        from .execution_suspension import read, child_references, children_settled, retained
        from .host.config import app_home
        identity = native_execution_id(session) or session['id']
        self._check_execution(session['id'], session)
        record = read(self.home or app_home(), identity)
        if record is None or (record['state'] == 'claimed' and record.get('kind') != 'child'
                and session['id'] not in self.workers and session['id'] not in self._preparations):
            result = {'supported': False, 'state': 'absent', 'resumeAfterHandoff': False,
                      'released': False, 'quiescent': False}
            # Absence of a pause record alone proves nothing about a writer.
            # Reuse normal stopped ownership; never invent a completed pause.
            try:
                with self.stopped_boundary(session):
                    result['quiescent'] = (
                        read(self.home or app_home(), identity) == record
                        and (record is None or not child_references(record)
                             or children_settled(self.home or app_home(), record,
                             lambda: self._check_execution(session['id'], session))))
            except (OSError, ValueError, RuntimeError):
                pass
            if record is None or result['quiescent']:
                return result
        if record.get('kind') == 'child':
            raise ValueError('A delegated execution cannot be controlled as a root')
        result = {'supported': True, 'state': record['state'], 'epoch': record['epoch'],
                  'revision': record['revision'], 'resumeAfterHandoff': record.get('resumeAfterHandoff', False),
                  'interruptionRevision': record['interruptionRevision'],
                  **({'generationId': record['envelope']['generation']['id']}
                     if (record.get('envelope', {}).get('generation') or {}).get('id') else {}),
                  'released': False}
        if retained(record) and record['interruptionRevision'] != session.get('interruptionRevision', 0):
            return {**result, 'state': 'cancel-pending', 'resumeAfterHandoff': False}
        if record['state'] != 'paused' or session['id'] in self.workers or session['id'] in self._preparations:
            return result
        from amplifier_foundation.session import SessionBusyError
        try:
            with self.stopped_boundary(session):
                result['released'] = read(self.home or app_home(), identity) == record
        except SessionBusyError:
            pass
        return result

    async def cancel_suspended(self, session, *, current=None):
        """Settle saved descendants before revoking the original root continuation.

        Admission and native ownership remain held across descendant settlement.
        A later Stop, move or writer change refuses the remaining writes; it never
        authorizes mounting an execution to discover whether cancellation worked.
        """
        sid = session['id']
        # Shutdown closes admission, not an already authorized Cancel. This
        # path never mounts a worker or admits input; the same writer/settlement
        # checks below still apply under the existing per-session lock.
        boundary = (self._locks.setdefault(sid, asyncio.Lock()) if self._closed
                    else self._admission(sid))
        async with boundary:
            return await self._cancel_suspended_locked(session, current=current)

    async def _cancel_suspended_locked(self, session, *, current=None, settling=None):
        from .execution_suspension import read, retained, save
        from .host.config import app_home
        from .execution_suspension import cancel_saved_children
        from amplifier_foundation.session import SharedSessionStore
        home = self.home or app_home()
        sid = session['id']
        identity = native_execution_id(session) or session['id']
        revision = session.get('interruptionRevision', 0)
        directory = session['workspace']
        execution_revision = session.get('executionRevision', 0)
        saved = read(home, identity)
        if not saved or not retained(saved) and saved['state'] != 'cancelled':
            return False
        if saved.get('kind') == 'child':
            raise ValueError('A delegated execution cannot be cancelled as a root')
        def check():
            self._check_execution(sid, session)
            if (session.get('interruptionRevision', 0) != revision or session['workspace'] != directory
                    or session.get('executionRevision', 0) != execution_revision
                    or (native_execution_id(session) or sid) != identity
                    or (current is not None and not current())):
                raise RuntimeError('The Stop owner changed before saved execution cancellation settled')
            row = self.workers.get(sid)
            if sid in self._preparations or self._row_settling(row, settling=settling):
                raise RuntimeError('Wait for this chat and its workers to settle before continuing.')
            if read(home, identity) != saved:
                raise RuntimeError('The saved execution changed during cancellation')
        check()
        held = await SharedSessionStore(directory, identity).acquire_async(app='amplifier-unified-stop-recovery')
        try:
            def check_writer():
                held.check()
                check()
            check_writer()
            await cancel_saved_children(home, identity, check_writer)
            if retained(saved):
                save(home, identity, {**saved, 'state': 'cancelled', 'resumeAfterHandoff': False,
                                     'revision': saved['revision'] + 1}, check_writer)
        finally:
            held.release()
        return True

    async def integration_validation_supported(self, session_id):
        """Require a positive current-worker capability; older adapters refuse."""
        row = self.workers.get(session_id)
        if not row or row['process'].returncode is not None or not row['ready'].done() or row['ready'].cancelled() or row['ready'].exception() is not None:
            return False
        try:
            async with asyncio.timeout(10):
                value = await self._request(session_id, 'dependencies', integrationValidation=True)
            supported = (self.workers.get(session_id) is row and row['process'].returncode is None
                         and value.get('integrationValidation') == 'admission-v1')
            if supported:
                row['integrationValidation'] = 'admission-v1'
            return supported
        except (RuntimeError, TimeoutError, AttributeError):
            return False

    async def dependencies(self, session_id, *, verify=False):
        """Inspect an existing worker without warming or acquiring its session."""
        row = self.workers.get(session_id)
        if not row or row['process'].returncode is not None or not row['ready'].done() or row['ready'].cancelled():
            return {'status': 'unavailable', 'sessionId': session_id, 'reason': 'No ready session runtime.'}
        if row['ready'].exception() is not None:
            return {'status': 'unavailable', 'sessionId': session_id, 'reason': 'Session runtime did not finish loading.'}
        try:
            return {**await self._request(session_id, 'dependencies', **({'verifyImports': True} if verify else {})), 'sessionId': session_id}
        except RuntimeError:
            return {'status': 'unknown', 'sessionId': session_id, 'reason': 'Runtime inspection did not return. No work was started.'}

    async def provenance(self, session_id, modules=()):
        """Inspect existing loaded origins; never start a worker."""
        row = self.workers.get(session_id)
        if not row or row['process'].returncode is not None or not row['ready'].done() or row['ready'].cancelled():
            return {'status': 'unknown', 'sessionId': session_id, 'reason': 'No ready session runtime.'}
        if row['ready'].exception() is not None:
            return {'status': 'unknown', 'sessionId': session_id, 'reason': 'Session runtime did not finish loading.'}
        try:
            async with asyncio.timeout(10):
                result = await self._request(session_id, 'dependencies', provenance=True, modules=list(modules))
            if self.workers.get(session_id) is not row or row['process'].returncode is not None:
                return {'status': 'unknown', 'sessionId': session_id, 'reason': 'Worker changed during loaded-source inspection.'}
            return {**result, 'sessionId': session_id, 'workerInstance': f"{row['process'].pid}:{row['started_at']}"}
        except (RuntimeError, TimeoutError):
            return {'status': 'unknown', 'sessionId': session_id, 'reason': 'Loaded-source inspection did not return. No work was started.'}

    async def context_maintenance(self, session_id):
        """Read one existing worker; do not enter lifecycle admission or execution."""
        from .context_maintenance import unavailable
        status, result = await self._observe_ready_worker(session_id, 'dependencies', {'contextMaintenance': True})
        return result if status == 'observed' else unavailable(status)

    async def context_recovery_status(self, session_id, arguments):
        """Read recovery state without starting, retiring or replacing a worker."""
        status, result = await self._observe_ready_worker(session_id, 'control',
            {'operation': 'context.recovery.status', 'arguments': arguments})
        return {'status': status, **({'result': result} if status == 'observed' else {})}

    async def _observe_ready_worker(self, session_id, op, args):
        from .context_maintenance import TIMEOUT
        row = self.workers.get(session_id)
        def ready():
            return (row is not None and self.workers.get(session_id) is row and not self._closed
                    and row['process'].returncode is None and row['ready'].done()
                    and not row['ready'].cancelled() and row['ready'].exception() is None
                    and not any(row.get(key) for key in ('closing', 'yielding', 'yielded', 'stop_task', 'retirement_task')))
        if not ready():
            return 'no_ready_worker', None
        pending = None
        try:
            async with asyncio.timeout(TIMEOUT):
                # _admission can schedule update retirement. A passive read
                # takes only the same lock, never its lifecycle side effects.
                async with self._locks.setdefault(session_id, asyncio.Lock()):
                    if not ready():
                        return 'worker_changed', None
                    pending = await self._admit(session_id, op, args, passive=True)
                result = await self._reply(*pending, op=op, args=args)
            return ('observed', result) if ready() else ('worker_changed', None)
        except TimeoutError:
            return 'inspection_timeout', None
        except (RuntimeError, ValueError, OSError):
            return 'observation_failed', None
        finally:
            if pending is not None:
                # Unlike an effectful command, this read owns no generation or
                # paid operation. Do not leave a busy fence on timeout/cancel.
                pending[0]['inflight'].discard(pending[1])

    async def resource_access(self, session_id, paths):
        """Read a ready worker's current file policy without mounting anything."""
        row = self.workers.get(session_id)
        unknown = {'status': 'unknown', 'paths': {}}
        if not row or row['process'].returncode is not None or not row['ready'].done() or row['ready'].cancelled():
            return unknown
        if row['ready'].exception() is not None:
            return unknown
        try:
            async with asyncio.timeout(10):
                result = await self._request(session_id, 'dependencies', resourceAccess=True, paths=paths)
            if self.workers.get(session_id) is not row or row['process'].returncode is not None:
                return unknown
            return result
        except (RuntimeError, TimeoutError):
            return unknown

    async def refresh_file_access(self, session_id, revision):
        """Refresh only an existing worker; never revive a retired runtime."""
        try:
            async with asyncio.timeout(FILE_ACCESS_REFRESH_TIMEOUT):
                async with self._admission(session_id):
                    row = self.workers.get(session_id)
                    if (not row or row['process'].returncode is not None or not row['ready'].done()
                            or row['ready'].cancelled() or row['ready'].exception() is not None):
                        return False
                    baseline = row.get('configurationStamp')
                    expected_path = row.get('sessionSettingsPath')
                    if not isinstance(baseline, list) or not isinstance(expected_path, str):
                        return False
                    pending = await self._admit(session_id, 'file_access.refresh',
                                                {'settingsRevision': revision})
                result = await self._reply(*pending, op='file_access.refresh',
                                           args={'settingsRevision': revision})
                if not isinstance(result, dict):
                    return False
                candidate = result.get('sessionSettingsStamp')
                digest = result.get('sessionSettingsDigest')
                if ({key: result.get(key) for key in ('settingsRevision', 'boundary')} !=
                        {'settingsRevision': revision, 'boundary': 'next-tool-call'}):
                    return False
                if (not isinstance(candidate, list) or len(candidate) != 2
                        or candidate[0] != expected_path
                        or (candidate[1] is not None and
                            (not isinstance(candidate[1], list) or len(candidate[1]) != 5
                             or any(type(value) is not int for value in candidate[1])))
                        or (digest is None) != (candidate[1] is None)
                        or (digest is not None and
                            (not isinstance(digest, str) or len(digest) != 64
                             or any(value not in '0123456789abcdef' for value in digest)))):
                    return False
                async with self._admission(session_id):
                    if (self.workers.get(session_id) is not row or row['process'].returncode is not None
                            or row.get('configurationStamp') is not baseline):
                        return False
                    matches = [index for index, entry in enumerate(baseline)
                               if isinstance(entry, list) and len(entry) == 2
                               and entry[0] == expected_path]
                    if len(matches) != 1:
                        return False
                    proposed = [list(entry) for entry in baseline]
                    proposed[matches[0]] = candidate
                    from .shared_state import configuration_path_digest, mounted_configuration_stamp
                    if (configuration_path_digest(expected_path) != digest
                            or mounted_configuration_stamp(
                                row['start_session']['workspace'], row['runtime_id'],
                                self.home or os.environ.get(
                                    "AMPLIFIER_WEB_HOME", Path.home() / ".amplifier-unified"),
                                extra_paths=row.get('configurationInputs', ())) != proposed):
                        return False
                    row['configurationStamp'] = proposed
                    return True
        except (RuntimeError, TimeoutError):
            return False


    async def shared_state_probe(self, request):
        """Run one read-only shared-state request inside the isolated runtime."""
        if not isinstance(request, dict):
            raise ValueError("Shared-state request must be an object.")
        command = await asyncio.to_thread(self._command)
        command[-1] = str(Path(__file__).with_name("shared_state_probe.py"))
        if _WINDOWS:
            return await self._windows_shared_state_probe(command, request)
        proc = await asyncio.create_subprocess_exec(
            *command, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=MAX_MESSAGE_BYTES,
        )
        try:
            proc.stdin.write(encode_message(request))
            await proc.stdin.drain()
            proc.stdin.close()
            line = await asyncio.wait_for(proc.stdout.readline(), 30)
            await asyncio.wait_for(proc.wait(), 30)
            response = json.loads(line) if line else None
            if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
                raise RuntimeError("Shared-state probe returned an invalid response.")
            if not response["ok"]:
                raise RuntimeError(response.get("error", {}).get("message") or "Shared-state probe failed.")
            return response["result"]
        except TimeoutError as exc:
            raise RuntimeError("The shared-state probe timed out without changing session ownership.") from exc
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    async def _windows_shared_state_probe(self, command, request):
        """Finite read-only probe uses the same containment, never a PID kill."""
        from .windows_jobs import WindowsOwnedProcess
        from .host.config import worker_environment
        job = await WindowsOwnedProcess.start(command, cwd=os.getcwd(),
            env=worker_environment(), trusted_python=getattr(sys, '_base_executable', None))

        async def discard_logs():
            # Drain without accumulating SDK logs or requiring newline framing.
            while await job.stderr.read(4096):
                pass

        logs = asyncio.create_task(discard_logs())
        try:
            async with asyncio.timeout(30):
                job.stdin.write(encode_message(request))
                await job.stdin.drain()
                job.stdin.close()
                line = await _BoundedWorkerLines(job.stdout).readline()
                result = await job.wait()
                await logs
            if result.payload_returncode != 0:
                raise RuntimeError('Shared-state probe did not exit successfully.')
            response = json.loads(line) if line else None
            if not isinstance(response, dict) or not isinstance(response.get("ok"), bool):
                raise RuntimeError("Shared-state probe returned an invalid response.")
            if not response["ok"]:
                raise RuntimeError(response.get("error", {}).get("message") or "Shared-state probe failed.")
            return response["result"]
        except TimeoutError as exc:
            raise RuntimeError("The shared-state probe timed out without changing session ownership.") from exc
        finally:
            try:
                await job.close()
            finally:
                logs.cancel()
                await asyncio.gather(logs, return_exceptions=True)

    async def message_worker(self, session_id, worker_id, text, input_id=None):
        return await self._request(session_id, "worker.message", worker_id=worker_id, text=text, input_id=input_id)

    async def steer_worker(self, session_id, worker_id, text):
        return await self._request(session_id, "worker.steer", worker_id=worker_id, text=text)

    async def stop_worker(self, session_id, worker_id):
        return await self._request(session_id, "worker.stop", worker_id=worker_id)

    async def stop(self, session_id, *, reason="stopped"):
        self._check_preparation_cleanup(session_id)
        self._retired.pop(session_id, None)
        preparation = self._preparations.get(session_id)
        if preparation and preparation.get('task') is not asyncio.current_task():
            if reason == 'stopped' or 'stop_reason' not in preparation:
                preparation['stop_reason'] = reason
            if reason == 'stopped':
                preparation['shutdown'] = False
            preparation["stopped"] = True
            if preparation["task"] is not None:
                preparation["task"].cancel()
                await asyncio.gather(preparation["task"], return_exceptions=True)
        row = self.workers.get(session_id)
        if not row:
            return
        # A real Stop wins even if maintenance already started shutdown. A later
        # refresh cannot downgrade an explicit Stop that owns this process.
        if reason == 'stopped' or 'stop_reason' not in row:
            row['stop_reason'] = reason
        retirement = row.get('retirement_task')
        if retirement and retirement is not asyncio.current_task() and not retirement.done():
            retirement.cancel()
            await asyncio.gather(retirement, return_exceptions=True)
        previous = row.get('stop_task')
        if previous and previous.done() and self._process_confirmed_dead(row):
            failure = None if previous.cancelled() else previous.exception()
            if previous.cancelled() or failure is not None:
                # Retry only settlement for this confirmed-dead process, never
                # another stop/input against a process whose outcome is unknown.
                _LOG.warning('Retrying stopped worker settlement for %s after %s', session_id,
                             'cancellation' if previous.cancelled() else 'failure',
                             exc_info=(type(failure), failure, failure.__traceback__) if failure else None)
                row.pop('stop_task')
        if "stop_task" not in row:
            row["stop_task"] = asyncio.create_task(self._stop_row(session_id, row))
        await asyncio.shield(row["stop_task"])

    async def _stop_row(self, session_id, row):
        # An exit already observed before the shutdown boundary is still a
        # crash. Let its reader record that evidence before cancelling readers.
        if row['process'].returncode is not None and not row['closing']:
            try:
                await asyncio.shield(row['reader'])
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                _LOG.warning('Settling exited worker %s after its reader was cancelled', session_id)
            except Exception:
                # A failed reader (including failed error publication) cannot
                # keep a reaped process mounted forever. Preserve its exception
                # and still require successful owner-bound settlement below.
                _LOG.warning('Settling exited worker %s after reader failure', session_id, exc_info=True)
        row["closing"] = True
        if not row["ready"].done():
            row["ready"].cancel()
        proc = row["process"]
        pause = None
        if row.get('stop_reason') == 'shutdown' and proc.returncode is None:
            from .execution_suspension import read
            home = self.home or os.environ.get('AMPLIFIER_WEB_HOME', Path.home()/'.amplifier-unified')
            try:
                self._check_execution(session_id, row.get('start_session'))
                saved = read(home, row['runtime_id'])
                if (saved and saved['state'] == 'paused' and saved.get('kind', 'root') == 'root'
                        and saved['runtime'] == row.get('execution_runtime')
                        and saved['interruptionRevision'] == row.get('start_session', {}).get('interruptionRevision', 0)):
                    pause = saved
            except (OSError, ValueError):
                # An uncertain frame is not permission to release/resume it.
                _LOG.warning('Paused shutdown proof unavailable for %s', session_id, exc_info=True)
        command = ({'op': 'control', 'operation': 'execution.release',
                    'arguments': {'epoch': pause['epoch']}} if pause else {'op': 'stop'})
        windows_owner = row.get('windows_owner')
        if windows_owner is not None:
            if proc.returncode is None:
                try:
                    # Bound the write as well as the wait: a full stdin pipe
                    # must not prevent job cleanup after a real user Stop.
                    async with asyncio.timeout(_WINDOWS_STOP_SECONDS):
                        await self._write(row, command)
                        await windows_owner.wait()
                except (TimeoutError, BrokenPipeError, ConnectionResetError):
                    await windows_owner.close()
            # Successful root exit alone is insufficient: require the retained
            # owner's zero-process/I/O proof before freeing leases and rows.
            await windows_owner.wait()
        elif proc.returncode is None:
            try:
                await self._write(row, command)
                await asyncio.wait_for(proc.wait(), 15)
            except (TimeoutError, BrokenPipeError, ConnectionResetError):
                await _terminate_worker_process(proc)
        if pause:
            # OS exit can precede consumption of session.closed(paused). Read
            # the original terminal proof before cancelling transport readers.
            try:
                await asyncio.wait_for(asyncio.shield(row['reader']), 15)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                _LOG.warning('Paused shutdown reader was cancelled for %s', session_id)
            except Exception:
                _LOG.warning('Paused shutdown terminal proof unavailable for %s', session_id, exc_info=True)
        for task in [row["reader"], row["stderr_task"], row["heartbeat"], *row["bridge_tasks"]]:
            if not task.done():
                task.cancel()
        await asyncio.gather(row["reader"], row["stderr_task"], row["heartbeat"], *row["bridge_tasks"], return_exceptions=True)
        try:
            try:
                await self._execution_ended(session_id, row, "stopped")
            except Exception:
                _LOG.warning('Failed to publish runtime.ended while stopping dead worker %s', session_id, exc_info=True)
            if pause and (row.get('stop_reason') == 'stopped'
                          or not row.get('paused_release') or proc.returncode != 0):
                # Explicit Cancel wins even if it arrived after the release write.
                # A forced/unconfirmed release likewise cannot leave Resume ready.
                # Reuse cancellation's original root/child writer, with this exact
                # confirmed-dead stop task as the only in-progress settlement.
                async with self._locks.setdefault(session_id, asyncio.Lock()):
                    def current():
                        saved = read(home, row['runtime_id'])
                        return (self.workers.get(session_id) is row and saved is not None
                                and all(saved[key] == pause[key]
                                        for key in ('epoch', 'runtime', 'interruptionRevision')))
                    await self._cancel_suspended_locked(row['start_session'], current=current, settling=row)
            cold = row.get('stop_reason') in {'configuration', 'shutdown', 'retention', 'update'}
            await self._emit_best_effort(session_id, row, "runtime.warmth" if cold else "runtime.status",
                              {"sessionId": session_id, "status": "cold" if cold else "stopped",
                               **({'phase': 'worker_startup'} if row.get('stop_reason') == 'startup' else {})})
        finally:
            if self._process_confirmed_dead(row) and self.workers.get(session_id) is row:
                self.workers.pop(session_id, None)
                if row.get('generation_lease'):
                    row['generation_lease'].unlink(missing_ok=True)

    def begin_shutdown(self):
        """Synchronously fence admission and classify only our live owners."""
        self._closed = True
        for preparation in self._preparations.values():
            preparation['stopped'] = True
            if preparation.get('stop_reason') != 'stopped':
                preparation.update(shutdown=True, stop_reason='shutdown')
            if preparation['task'] is not None:
                preparation['task'].cancel()
        for row in self.workers.values():
            if row['process'].returncode is None:
                row['closing'] = True
                if row.get('stop_reason') != 'stopped':
                    row['stop_reason'] = 'shutdown'

    async def close(self):
        self.begin_shutdown()
        await self.retention.close()
        await asyncio.gather(*(self.stop(sid, reason='shutdown') for sid in set(self.workers) | set(self._preparations)), return_exceptions=True)
        self._retired.clear()
        self._ephemeral_mcp.clear()

    async def spawn_worker(self, session, instruction, input_id, emit):
        """Ask the configured root to delegate through its normal tool hooks."""
        return await self.send(session,
            "Please delegate this request to a suitable configured agent as a persistent worker lane. "
            "Use the normal delegate tool and preserve all approval checks. Report the actual worker identity "
            "once created; if delegation is unavailable, explain that honestly. Request:\n\n" + instruction,
            input_id, emit)


_PROBE_RUNTIME_LOCK = threading.Lock()
_PROBE_RUNTIME_MANAGER: RuntimeManager | None = None


def clear_probe_runtime_cache() -> None:
    """Reset the shared probe RuntimeManager and verified runtime caches (primarily for tests)."""
    global _PROBE_RUNTIME_MANAGER
    from . import consumer_runtime
    with _PROBE_RUNTIME_LOCK:
        _PROBE_RUNTIME_MANAGER = None
    consumer_runtime.clear_verified_runtime_cache()


def probe_command(script: Path | str, *, home=None, release=_CURRENT_GENERATION) -> list[str]:
    """Resolve the Python command prefix for a short-lived host probe script.

    Reuses one process-scoped RuntimeManager's immutable-bundle verification
    cache (keyed by folder, expected SHA-256, bundle.json stat signature, and
    loader identity) so repeated provider/auth/portability/registry/draft probes
    do not re-walk and SHA-256 hash gigabytes of packaged bundle files on every
    call. Safe to invoke from asyncio.to_thread(); concurrent callers coalesce
    onto a single bundle verification.
    """
    global _PROBE_RUNTIME_MANAGER
    with _PROBE_RUNTIME_LOCK:
        if _PROBE_RUNTIME_MANAGER is None:
            _PROBE_RUNTIME_MANAGER = RuntimeManager()
        manager = _PROBE_RUNTIME_MANAGER
    if release is _CURRENT_GENERATION and home is None:
        prefix = manager._command()[:-1]
    else:
        prefix = manager._command(release, home=home)[:-1]
    return [*prefix, str(script)]
