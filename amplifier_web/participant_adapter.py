"""Transport adapter boundary separating native Amplifier loops from external ACP participants.

Collapses transport-level ``if session.get('externalAgent'):`` branching in
``AppService``, ``queued_delivery``, and ``questions`` behind one minimal
``ParticipantAdapter`` protocol with two implementations:
``NativeLoopAdapter`` and ``AcpParticipantAdapter`` (direct or shared room).
"""
import asyncio
import copy
import time
from typing import Any, NoReturn, Protocol

from .errors import AppError
from .participant_capabilities import (
    EXTERNAL_DIRECT_CAPABILITIES,
    EXTERNAL_SHARED_CAPABILITIES,
    NATIVE_CAPABILITIES,
    ParticipantCapabilities,
    capabilities_for,
)


class ParticipantAdapter(Protocol):
    """Uniform transport/lifecycle boundary for a conversation's participant(s)."""

    capabilities: ParticipantCapabilities
    shared: bool

    def restore(self, session: dict[str, Any]) -> None: ...
    def check_send_ready(self, session: dict[str, Any], args: dict[str, Any]) -> None: ...
    def prepare_send(self, session: dict[str, Any], message: dict[str, Any], args: dict[str, Any]) -> None: ...
    def admit_send(self, session: dict[str, Any], message: dict[str, Any], text: str, input_id: str) -> None: ...
    def dispatch_snapshot(self, session: dict[str, Any]) -> dict[str, Any]: ...
    def check_retry_ready(self, session: dict[str, Any]) -> None: ...
    def admit_retry(self, session: dict[str, Any], message: dict[str, Any]) -> None: ...
    def prepare_stop(self, session: dict[str, Any]) -> None: ...
    def on_delivery_status(self, session: dict[str, Any], input_id: str, status: str) -> None: ...
    def interpret_retry_result(self, result: Any) -> dict[str, Any] | None: ...
    def check_question_answer_ready(self, session: dict[str, Any]) -> None: ...
    def submit_question_answer(
        self,
        questions: Any,
        session: dict[str, Any],
        record: dict[str, Any],
        prompt: str,
        input_id: str,
        attachments: list[Any],
        pending: list[Any],
    ) -> dict[str, Any] | None: ...

    async def on_retry_error(
        self, session: dict[str, Any], input_id: str, before: dict[str, Any], exc: Exception,
    ) -> NoReturn: ...

    async def send(
        self,
        session: dict[str, Any],
        text: str,
        input_id: str,
        *,
        previous_activity: Any = None,
        preserve_draft: bool = False,
        retry: bool = False,
        known_undelivered: bool = False,
    ) -> Any: ...

    async def stop(self, sid: str, *, boundary: Any = None, current: Any = None) -> Any: ...
    async def check_delivery(self, sid: str, input_id: str) -> Any: ...
    async def load_history_page(self, session_id: str, before: Any, limit: Any) -> None: ...
    async def drain_queue(self, session_id: str, explicit_resume: bool = False) -> Any: ...


class NativeLoopAdapter:
    """Adapter for conversations backed by the local Amplifier runtime loop."""

    capabilities: ParticipantCapabilities = NATIVE_CAPABILITIES
    shared: bool = False

    def __init__(self, service: Any) -> None:
        self.service = service

    def restore(self, session: dict[str, Any]) -> None:
        return None

    def check_send_ready(self, session: dict[str, Any], args: dict[str, Any]) -> None:
        if not self.service.runtime:
            raise AppError("The Amplifier runtime is unavailable.")
        if args.get('recipientAgentId'):
            raise AppError('Choose a participant only in an external-agent conversation.')

    def prepare_send(self, session: dict[str, Any], message: dict[str, Any], args: dict[str, Any]) -> None:
        return None

    def admit_send(self, session: dict[str, Any], message: dict[str, Any], text: str, input_id: str) -> None:
        return None

    def dispatch_snapshot(self, session: dict[str, Any]) -> dict[str, Any]:
        from .cold_display import cold_snapshot
        return cold_snapshot(session)

    def check_retry_ready(self, session: dict[str, Any]) -> None:
        if not self.service.runtime or not hasattr(self.service.runtime, 'retry'):
            raise AppError('This runtime does not support message recovery.', 409)

    def admit_retry(self, session: dict[str, Any], message: dict[str, Any]) -> None:
        return None

    def prepare_stop(self, session: dict[str, Any]) -> None:
        session['status'] = 'stopping'

    def on_delivery_status(self, session: dict[str, Any], input_id: str, status: str) -> None:
        return None

    def interpret_retry_result(self, result: Any) -> dict[str, Any] | None:
        if not (isinstance(result, dict) and result.get('duplicate')):
            return {'delivery': 'accepted', 'resent': True}
        return None

    def check_question_answer_ready(self, session: dict[str, Any]) -> None:
        if not self.service.runtime:
            raise AppError("The Amplifier runtime is unavailable. The question is still pending.", 409)

    def submit_question_answer(
        self,
        questions: Any,
        session: dict[str, Any],
        record: dict[str, Any],
        prompt: str,
        input_id: str,
        attachments: list[Any],
        pending: list[Any],
    ) -> dict[str, Any] | None:
        return None

    async def on_retry_error(
        self, session: dict[str, Any], input_id: str, before: dict[str, Any], exc: Exception,
    ) -> NoReturn:
        raise exc

    async def send(
        self,
        session: dict[str, Any],
        text: str,
        input_id: str,
        *,
        previous_activity: Any = None,
        preserve_draft: bool = False,
        retry: bool = False,
        known_undelivered: bool = False,
    ) -> Any:
        return await self.service._send_native(
            session, text, input_id, previous_activity, preserve_draft,
            retry=retry, known_undelivered=known_undelivered,
        )

    async def stop(self, sid: str, *, boundary: Any = None, current: Any = None) -> Any:
        return await self.service._stop_native(sid, boundary=boundary, current=current)

    async def check_delivery(self, sid: str, input_id: str) -> Any:
        return await self.service._check_native_delivery(sid, input_id)

    async def load_history_page(self, session_id: str, before: Any, limit: Any) -> None:
        await self.service.history.load(session_id, before=before, limit=limit, canonical=True)

    async def drain_queue(self, session_id: str, explicit_resume: bool = False) -> Any:
        from .queued_delivery import _drain_native
        return await _drain_native(self.service, session_id, explicit_resume)


class AcpParticipantAdapter:
    """Adapter for direct or shared-room external ACP participant conversations."""

    def __init__(self, service: Any, *, shared: bool = False) -> None:
        self.service = service
        self.shared = shared
        self.capabilities = EXTERNAL_SHARED_CAPABILITIES if shared else EXTERNAL_DIRECT_CAPABILITIES

    def restore(self, session: dict[str, Any]) -> None:
        self.service.external_conversations.restore(session)

    def check_send_ready(self, session: dict[str, Any], args: dict[str, Any]) -> None:
        return None

    def prepare_send(self, session: dict[str, Any], message: dict[str, Any], args: dict[str, Any]) -> None:
        self.service.external_conversations.capture_recipient(session, message, args.get('recipientAgentId'))

    def admit_send(self, session: dict[str, Any], message: dict[str, Any], text: str, input_id: str) -> None:
        if not self.shared:
            from .execution import ensure_turn
            ensure_turn(session, input_id, text)
        self.service.external_conversations.admit(session, message)

    def dispatch_snapshot(self, session: dict[str, Any]) -> dict[str, Any]:
        if self.shared:
            # Shared publication has no single native turn. Its owner resolves
            # participants under the lock; retain only this accepted input's
            # cancellation boundary across dispatch.
            return {
                'id': session['id'],
                'externalAgent': {'participation': 'shared'},
                'interruptionRevision': session.get('interruptionRevision', 0),
            }
        from .cold_display import cold_snapshot
        return cold_snapshot(session)

    def check_retry_ready(self, session: dict[str, Any]) -> None:
        return None

    def admit_retry(self, session: dict[str, Any], message: dict[str, Any]) -> None:
        self.service.external_conversations.admit(session, message)

    def prepare_stop(self, session: dict[str, Any]) -> None:
        from .external_queue import clear
        clear(self.service, session)
        self.service.external_returns.cancel_pending_on_stop(session)
        external = session.get('externalAgent')
        if not isinstance(external, dict) or external.get('status') not in {'unknown', 'error'}:
            session['status'] = 'stopping'

    def on_delivery_status(self, session: dict[str, Any], input_id: str, status: str) -> None:
        if status not in {'unknown', 'failed'}:
            return
        questions = getattr(self.service, 'questions', None)
        if not questions:
            return
        record = questions.for_input(session['id'], input_id)
        if record and record['delivery']['status'] in {'sending', 'queued'}:
            record['delivery']['status'] = 'unknown' if status == 'unknown' else 'rejected'
            questions.store.put(record)
            questions.sync({session['id']})

    def interpret_retry_result(self, result: Any) -> dict[str, Any] | None:
        delivery = result.get('delivery', 'sending') if isinstance(result, dict) else 'sending'
        return {'delivery': delivery, 'resent': delivery == 'sending'}

    def check_question_answer_ready(self, session: dict[str, Any]) -> None:
        return None

    def submit_question_answer(
        self,
        questions: Any,
        session: dict[str, Any],
        record: dict[str, Any],
        prompt: str,
        input_id: str,
        attachments: list[Any],
        pending: list[Any],
    ) -> dict[str, Any] | None:
        from .external_queue import drain
        from .message_queue import enqueue
        if attachments:
            raise AppError('This external decision card currently accepts text answers only.', 409)
        enqueue(self.service, session, {
            'text': prompt, 'preserveDraft': True,
            'recipientAgentId': record['createdBy'].get('participantId'),
            'deliveryMode': 'after_turn',
        }, input_id, 'user')
        record['delivery']['status'] = 'queued'
        record.update(revision=record['revision'] + 1, updatedAt=time.time())
        questions.store.put(record)
        pending.append((drain, (self.service, session['id'])))
        return copy.deepcopy(record)

    async def on_retry_error(
        self, session: dict[str, Any], input_id: str, before: dict[str, Any], exc: Exception,
    ) -> NoReturn:
        # External admission failed before launching a turn (e.g. endpoint
        # changed or settings edit started between dispatch and send).
        async with self.service.lock:
            current = self.service._session(session['id'], hydrate=False)
            external = current.get('externalAgent')
            if (isinstance(external, dict) and external.get('activeInputId') == input_id
                    and session['id'] not in self.service.external_conversations.turns):
                external.pop('activeInputId', None)
                external.pop('activeAgentId', None)
                self.service._delivery(current, input_id, before['delivery'])
                self.service._restore_unstarted_retry(
                    current, session, input_id, before,
                    'Resend was not started. Your saved message was preserved.',
                )
                self.service._publish_changes(sessions={session['id']})
        status = getattr(exc, 'status', 409)
        raise AppError(
            str(exc), status, code='external_retry_rejected',
            receipt={'delivery': before['delivery'], 'inputId': input_id, 'sessionId': session['id']},
        ) from exc

    async def send(
        self,
        session: dict[str, Any],
        text: str,
        input_id: str,
        *,
        previous_activity: Any = None,
        preserve_draft: bool = False,
        retry: bool = False,
        known_undelivered: bool = False,
    ) -> Any:
        return await self.service.external_conversations.send(
            session, text, input_id, preserve_draft,
            retry=retry, known_undelivered=known_undelivered,
        )

    async def stop(self, sid: str, *, boundary: Any = None, current: Any = None) -> Any:
        return await asyncio.gather(
            self.service.computers.interrupt(sid),
            self.service.external_conversations.stop(sid),
        )

    async def check_delivery(self, sid: str, input_id: str) -> Any:
        async with self.service.lock:
            return self.service.external_conversations.delivery(self.service._session(sid), input_id)

    async def load_history_page(self, session_id: str, before: Any, limit: Any) -> None:
        return None

    async def drain_queue(self, session_id: str, explicit_resume: bool = False) -> Any:
        from .external_queue import drain as external_drain
        return await external_drain(self.service, session_id, explicit_resume)


def adapter_for(service: Any, session: dict[str, Any] | None) -> ParticipantAdapter:
    """Return the cached ParticipantAdapter matching ``session``'s capabilities."""
    adapters = getattr(service, '_participant_adapters', None)
    if adapters is None:
        adapters = (
            NativeLoopAdapter(service),
            AcpParticipantAdapter(service, shared=False),
            AcpParticipantAdapter(service, shared=True),
        )
        service._participant_adapters = adapters
    caps = capabilities_for(session)
    if caps.native_runtime:
        return adapters[0]
    if caps is EXTERNAL_SHARED_CAPABILITIES:
        return adapters[2]
    return adapters[1]
