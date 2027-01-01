"""Experimental trusted attachment to the existing composite execution owner.

AppService and RuntimeManager retain lifecycle, authority, history and accounting.
This adapter owns only connection observations and unsettled response waiters.
It is not a remotely authenticated service or an independent native runtime.
"""
from __future__ import annotations

import asyncio
import copy
import json
import uuid
from pathlib import Path

from .conversation_participants import LOCAL_PARTICIPANT_ID, is_mixed_conversation
from .participant_capabilities import capabilities_for
from .runtime_event_batches import EventSink, MAX_EVENTS
from .runtime_protocol import MAX_MESSAGE_BYTES
from .errors import AppError


def _native_status(service, session):
    fn = getattr(service, "_native_status", None)
    if callable(fn):
        return fn(session)
    return session.get("status", "idle")


class Projection:
    """One bounded drain per active input; backpressure cannot block the owner."""
    def __init__(self, observe):
        self.observe = observe
        self.queue = asyncio.Queue(maxsize=MAX_EVENTS)
        self.bytes = 0
        self.failed = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.drain())

    def fail(self, message):
        if not self.failed.done():
            self.failed.set_result(message)

    def offer(self, event):
        if self.failed.done():
            return
        try:
            size = len(json.dumps(event, ensure_ascii=False).encode())
        except (TypeError, ValueError):
            self.fail("Observation could not be encoded; inspect retained owner state.")
            return
        if self.queue.full() or self.bytes + size > MAX_MESSAGE_BYTES:
            self.fail("Observer backlog exceeded the native frame/batch bound; native work may continue. Inspect retained owner state.")
            return
        self.bytes += size
        self.queue.put_nowait((event, size))

    async def drain(self):
        while True:
            event, size = await self.queue.get()
            try:
                await self.observe(event)
            except Exception:
                self.fail("Observation delivery failed; native work may continue. Inspect retained owner state.")
            finally:
                self.bytes -= size
                self.queue.task_done()

    async def finish(self):
        joined = asyncio.create_task(self.queue.join())
        try:
            await asyncio.wait({joined, self.failed}, return_when=asyncio.FIRST_COMPLETED)
            if self.failed.done():
                raise ValueError(self.failed.result())
        finally:
            joined.cancel()
            await asyncio.gather(joined, return_exceptions=True)

    async def close(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.failed.cancel()


class ExecutionObservers:
    """One service-lifetime tap, including callbacks held by resident workers."""
    def __init__(self, service):
        self.service = service
        self.original = service.on_runtime_event
        self.attachments = set()
        self.sink = EventSink(self.event, self.events)
        service.on_runtime_event = self.sink

    def remove(self, attachment):
        self.attachments.discard(attachment)

    async def event(self, kind, payload):
        await self.original(kind, payload)
        for attachment in tuple(self.attachments):
            await attachment.observe(kind, payload)

    async def events(self, rows):
        await self.original.batch(rows)
        for kind, payload in rows:
            for attachment in tuple(self.attachments):
                await attachment.observe(kind, payload)


def ensure_observers(service):
    """Install the shared tap before a worker can capture its event callback."""
    observers = getattr(service, "_execution_observers", None)
    if observers is None:
        observers = service._execution_observers = ExecutionObservers(service)
    return observers


class ExecutionOwner:
    def __init__(self, service, *, workspace, bundle, origin, enable_mcp=False, agent_created=False):
        self.service = service
        self.workspace = Path(workspace).resolve(strict=True)
        self.bundle = bundle
        # Trusted construction supplies the principal; peer input cannot change it.
        self.origin = origin
        self.agent_created = bool(agent_created)
        self.mcp_capabilities = {"http": True} if enable_mcp else None
        self._attachment_id = str(uuid.uuid4())
        self.attached = set()
        self.pending = {}
        self._disconnected = False
        self._retiring = False
        self._retired = None
        self.retirement_hint = None
        self.request_permission = None
        self.approval_policy = False
        self.attachment_guard = None
        self._retirement_hint_task = None
        self._observers = ensure_observers(service)
        self._observers.attachments.add(self)

    def require_connection(self):
        if self._disconnected:
            raise ValueError("Execution attachment is disconnected")
        if self._retiring or self._retired:
            raise ValueError("Execution attachment retirement is in progress or confirmed")

    async def _attach_session(self, identity, mcp_servers):
        self.require_connection()
        if self.mcp_capabilities is not None:
            await self.service.runtime.bind_ephemeral_mcp(identity, self._attachment_id, mcp_servers or {})
            try:
                self.require_connection()
            except ValueError:
                self.service.runtime.release_ephemeral_mcp(identity, self._attachment_id)
                raise
        self.attached.add(identity)
        return identity

    async def create(self, cwd, *, mcp_servers=None, agent_created=None, execution_session_id=None):
        self.require_connection()
        if mcp_servers is not None and self.mcp_capabilities is None:
            raise ValueError("MCP attachment is not enabled by this trusted launcher")
        if mcp_servers is not None and not isinstance(mcp_servers, dict):
            raise ValueError("Ephemeral MCP servers must be a mapping")
        if Path(cwd).resolve(strict=True) != self.workspace:
            raise ValueError("This execution owner is bound to a different workspace")
        payload = {"workspace": str(self.workspace), "bundle": self.bundle, "select": False}
        if self.agent_created or bool(agent_created):
            payload["agentCreated"] = True
        if execution_session_id is not None:
            payload["executionSessionId"] = execution_session_id
        receipt = await self.service.dispatch("session.create", payload, origin=self.origin, include_state=False)
        identity = receipt["result"]["sessionId"]
        return await self._attach_session(identity, mcp_servers)

    async def attach(self, identity, cwd, *, mcp_servers=None):
        """Attach to saved metadata; prompt admission still owns native resume.

        Reading an attachment must not hydrate history, select a browser chat,
        start a runtime or imply that its exclusive writer has been acquired.
        """
        self.require_connection()
        if mcp_servers is not None and self.mcp_capabilities is None:
            raise ValueError("MCP attachment is not enabled by this trusted launcher")
        if mcp_servers is not None and not isinstance(mcp_servers, dict):
            raise ValueError("Ephemeral MCP servers must be a mapping")
        if not isinstance(identity, str) or not identity:
            raise ValueError("An exact saved conversation identity is required")
        requested = Path(cwd).resolve(strict=True)
        async with self.service.lock:
            source, = self.service._session_read_sources([identity], (
                "id", "workspace", "workingDirectory", "sessionKind", "externalAgent", "participants"))
            if source["id"] != identity:
                raise ValueError("Use the exact saved conversation identity")
            if source.get("sessionKind") != "root":
                raise ValueError("Only saved root conversations support this attachment")
            if not capabilities_for(source).native_runtime:
                raise ValueError("Only native Amplifier conversations support this attachment")
            workspace = source.get("workspace")
            if not workspace or Path(workspace).resolve(strict=True) != self.workspace:
                raise ValueError("This conversation belongs to a different workspace")
            location = source.get("workingDirectory") or workspace
            if requested != Path(location).resolve(strict=True):
                raise ValueError("cwd does not match the saved execution location")
        return await self._attach_session(identity, mcp_servers)

    def require_attachment(self, identity):
        self.require_connection()
        if identity not in self.attached:
            raise ValueError("Execution is not attached to this connection")

    async def prompt(self, identity, input_id, text, on_event, *,
                     expected_interruption_revision=None, admission_check=None, origin=None):
        self.require_attachment(identity)
        if identity in self.pending:
            raise ValueError("This execution already has an unsettled input")
        delivery = Projection(on_event)
        row = {"input": input_id, "delivery": delivery, "stop": None,
               "stopped": asyncio.get_running_loop().create_future(),
               "approval_ids": set(), "approval_task": None}
        self.pending[identity] = row
        waiter = None
        try:
            # The owner may already be executing while its admission ACK waits.
            # Detaching this observer must not cancel that dispatch or its work.
            args = {"sessionId": identity, "text": text}
            if expected_interruption_revision is not None:
                args["expectedInterruptionRevision"] = expected_interruption_revision
            target_session = None
            lookup = getattr(self.service, "_session", None)
            if callable(lookup):
                try:
                    target_session = lookup(identity, hydrate=False)
                except AppError:
                    target_session = None
            if is_mixed_conversation(target_session):
                args["recipientAgentId"] = LOCAL_PARTICIPANT_ID
            admission = self.service._task(self.service.dispatch("conversation.send", args,
                origin=origin or self.origin, command_id=input_id, include_state=False,
                **({"caller_session_id": identity} if origin is not None else {}),
                **({"admission_check": admission_check} if admission_check is not None else {})))
            admission.add_done_callback(lambda task: None if task.cancelled() else task.exception())
            done, _ = await asyncio.wait({admission, delivery.failed}, return_when=asyncio.FIRST_COMPLETED)
            if delivery.failed in done:
                raise ValueError(delivery.failed.result())
            receipt = admission.result()
            if receipt.get("duplicate"):
                raise ValueError("Input was already admitted; inspect retained owner state before retrying")
            waiter = asyncio.create_task(self.service.wait_for_response(identity, input_id, timeout=None))
            done, _ = await asyncio.wait({waiter, delivery.failed}, return_when=asyncio.FIRST_COMPLETED)
            if delivery.failed in done:
                raise ValueError(delivery.failed.result())
            try:
                result = waiter.result()
                outcome = {"outcome": "completed", "text": result.get("text", "")}
            except AppError:
                # Detached/failed is not cancellation. Require this exact Stop
                # command and the owner's post-runtime-stop observation.
                if row["stop"] is None:
                    raise
                await asyncio.wait({row["stopped"], delivery.failed}, return_when=asyncio.FIRST_COMPLETED)
                if delivery.failed.done():
                    raise ValueError(delivery.failed.result())
                stop_error = row["stopped"].result()
                if stop_error:
                    raise ValueError(stop_error)
                outcome = {"outcome": "cancelled"}
            await delivery.finish()
            return outcome
        finally:
            if waiter is not None:
                waiter.cancel()
                await asyncio.gather(waiter, return_exceptions=True)
            if self.pending.get(identity) is row:
                del self.pending[identity]
            row["stopped"].cancel()
            if row["approval_task"] is not None:
                row["approval_task"].cancel()
                await asyncio.gather(row["approval_task"], return_exceptions=True)
            await delivery.close()

    async def cancel(self, identity):
        self.require_attachment(identity)
        row = self.pending.get(identity)
        if row is None or row["stop"] is not None:
            return
        command = str(uuid.uuid4())
        row["stop"] = command
        stop_args = {"sessionId": identity}
        lookup = getattr(self.service, "_session", None)
        if callable(lookup):
            try:
                if is_mixed_conversation(lookup(identity, hydrate=False)):
                    stop_args["participantId"] = LOCAL_PARTICIPANT_ID
            except AppError:
                pass
        try:
            await self.service.dispatch("conversation.stop", stop_args,
                origin=self.origin, command_id=command, include_state=False,
                **({'admission_check': lambda: self.attachment_guard(identity)}
                   if self.attachment_guard is not None else {}))
        except BaseException:
            if row["stop"] == command:
                row["stop"] = None
                row["delivery"].fail("Stop did not settle; inspect retained owner state before retrying.")
            raise

    async def release(self, identity):
        """Detach observation only; neither Stop nor history deletion is implied."""
        self.attached.discard(identity)
        if self.mcp_capabilities is not None:
            self.service.runtime.release_ephemeral_mcp(identity, self._attachment_id)
        if identity in self.pending:
            self.pending[identity]["delivery"].fail("Observation detached; native work may continue. Inspect retained owner state.")

    async def retire(self, identity):
        """One attached session only: success permits closing this connection."""
        if self._retired == identity and not self._disconnected:
            return 'retired'  # A lost acknowledgement never requires new work.
        self.require_attachment(identity)
        if self.attached != {identity} or self.pending:
            return 'busy'
        def occupied():
            return (self._disconnected or self.attached != {identity}
                    or any(identity in owner.pending for owner in self._observers.attachments))
        if occupied():
            return 'busy'
        self._retiring = True
        try:
            disposition = await self.service.runtime.retire_attachment(
                identity, self._attachment_id, guard=occupied)
            if disposition == 'retired':
                self._retired = identity
                self.attached.discard(identity)
            return disposition
        finally:
            self._retiring = False

    async def approvals(self, identity, row):
        try:
            while row["approval_ids"]:
                identities = row["approval_ids"]
                row["approval_ids"] = set()
                # Full remains the existing owner's decision. Joining its actual
                # completion avoids mistaking a pending worker ACK for Ask.
                task = self.service._task(self.service.access_mode.settle(identity, wait=True))
                await asyncio.shield(task)
                session = self.service._session(identity, hydrate=False)
                for approval in list(session.get('approvals', [])):
                    if (approval.get('id') not in identities or approval.get('status') != 'pending'
                            or approval.get('source') == 'external'):
                        continue
                    if self.request_permission is None:
                        row["delivery"].fail("Interactive approval is unavailable on this attachment. The owner retains the pending request; inspect it before retrying. No decision or work was replayed.")
                        return
                    captured = self.service.approval_request_hash(session, approval)
                    stop = session.get('interruptionRevision', 0)
                    offered = copy.deepcopy(approval)
                    offered.pop('policyScope', None)  # Worker prose/metadata is not policy authority.
                    scope = None
                    if self.approval_policy:
                        from .approval_policy import descriptor
                        scope = descriptor(self.service, session, approval)
                        if scope:
                            offered['policyScope'] = scope
                    choice = await self.request_permission(identity, offered)
                    # The transport returns a choice, never an authority object.
                    # Canonical policy rechecks the captured request at commit.
                    if (self.pending.get(identity) is not row or self._disconnected
                            or identity not in self.attached or session.get('interruptionRevision', 0) != stop):
                        continue
                    if approval.get('status') != 'pending':
                        continue  # Another genuine owner decision already won.
                    if choice not in {'allow', 'deny'}:
                        raise ValueError('The approval client returned a choice that was not offered.')
                    await self.service.dispatch('approval.respond', {'sessionId': identity, 'id': approval['id'],
                        'decision': choice, 'expectedRequestHash': captured,
                        **({'expectedApprovalScope': scope['key']} if scope else {})},
                        origin=self.origin, command_id=str(uuid.uuid4()), include_state=False,
                        **({'admission_check': lambda: self.attachment_guard(identity)}
                           if self.attachment_guard is not None else {}))
        except Exception:
            row["delivery"].fail("Approval settlement is unresolved; inspect retained owner state before retrying.")
        finally:
            row["approval_task"] = None

    async def observe(self, kind, payload):
        identity = payload.get("sessionId")
        candidate = kind == 'runtime.retirement_requested'
        if (candidate and self.attached == {identity} and not self._disconnected
                and not self._retiring and self.retirement_hint is not None
                and (self._retirement_hint_task is None or self._retirement_hint_task.done())):
            # This is only an opportunity to ask the native owner. Never wait
            # for a client socket on the canonical runtime event reader.
            async def hint():
                try:
                    await self.retirement_hint(identity)
                except Exception:
                    pass  # Losing an advisory event cannot authorize cleanup.
            self._retirement_hint_task = asyncio.create_task(hint())
        row = self.pending.get(identity)
        if row is None or identity not in self.attached:
            return
        input_id = row["input"]
        if kind == "approval.requested":
            row["approval_ids"].add(payload.get("id"))
            if row["approval_task"] is None:
                row["approval_task"] = asyncio.create_task(self.approvals(identity, row))
            return
        if kind in {"assistant.delta", "assistant.message"}:
            if payload.get("inputId") != input_id:
                return
            if payload.get("agentId") not in (None, LOCAL_PARTICIPANT_ID):
                return
            event = {"type": kind, "text": payload.get("text", "")}
        elif kind == "execution.event":
            if payload.get("turnId") != input_id:
                return
            # Model accounting was already persisted by the canonical owner.
            # Only public tool observations are useful to the attached client.
            if payload.get("kind") not in {"tool", "llm"}:
                return
            event = {"type": kind, "event": {key: payload[key] for key in
                ("id", "sessionId", "toolCallId", "kind", "phase", "label", "input", "output", "lifecycle")
                if key in payload and (key not in {"input", "output"} or payload.get("kind") == "tool")}}
        elif kind == "runtime.error":
            current = self.service._session(identity, hydrate=False)
            if (row["stop"] is not None and not row["stopped"].done()
                    and _native_status(self.service, current) == "error"
                    and (current.get("lastInterruption") or {}).get("commandId") == row["stop"]):
                # A rejected/stale event must not settle this wait. Completion
                # still wins in the canonical waiter before this result is used.
                row["stopped"].set_result("Stop did not settle; inspect retained owner state before retrying.")
            return
        elif kind == "runtime.status" and payload.get("status") == "stopped":
            current = self.service._session(identity, hydrate=False)
            if (row["stop"] is not None and not row["stopped"].done()
                    and _native_status(self.service, current) == "stopped"):
                if (current.get("lastInterruption") or {}).get("commandId") == row["stop"]:
                    row["stopped"].set_result(None)
                else:
                    row["delivery"].fail("A different interruption ended this turn; inspect retained owner state.")
            return
        else:
            return
        row["delivery"].offer(event)

    async def close(self):
        """Standalone launcher shutdown; shared clients must use disconnect()."""
        try:
            await self.service.close()
        finally:
            await self.disconnect()

    async def disconnect(self):
        """Retire this connection's observations without stopping accepted work."""
        self._disconnected = True
        rows = list(self.pending.values())
        try:
            for identity in tuple(self.attached):
                await self.release(identity)
        finally:
            self._observers.remove(self)
            if self._retirement_hint_task is not None:
                self._retirement_hint_task.cancel()
                await asyncio.gather(self._retirement_hint_task, return_exceptions=True)
            for row in rows:
                row["delivery"].fail("Observation detached; native work may continue. Inspect retained owner state.")
            await asyncio.gather(*(row["delivery"].close() for row in rows))
