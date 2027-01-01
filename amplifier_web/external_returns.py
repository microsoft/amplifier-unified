"""Bounded, durable Connection requested returns for direct external ACP conversations."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import time
from typing import Any
import uuid

from .errors import AppError
from .external_conversation import addressed, is_external
from .shared_conversation import is_shared

MIN_DELAY_SECONDS = 10
MAX_DELAY_SECONDS = 604800  # 7 days
MAX_PENDING_PER_CONVERSATION = 8
MAX_PURPOSE_LENGTH = 1000
RECENT_SETTLED_LIMIT = 20
TICK_INTERVAL_SECONDS = 2.0

REQUEST_ID_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,256}$')
_READ_ONLY_OWNERSHIP = frozenset({'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'})

LIMITS = {
    'minDelaySeconds': MIN_DELAY_SECONDS,
    'maxDelaySeconds': MAX_DELAY_SECONDS,
    'maxPendingPerConversation': MAX_PENDING_PER_CONVERSATION,
    'maxPurposeLength': MAX_PURPOSE_LENGTH,
}

_COLUMNS = (
    'id', 'session_id', 'participant_id', 'participant_label', 'request_id',
    'fingerprint', 'purpose', 'due_at', 'created_at', 'updated_at',
    'interruption_revision', 'status', 'cancelled_by', 'outcome',
    'message_id', 'error', 'revision',
)
_SELECT_COLUMNS = ', '.join(_COLUMNS)


def definitions(schema, string):
    sid = {'sessionId': string(200)}
    return {
        'requestedReturn.list': (
            'List pending and recent settled external requested returns in this conversation, with host bounds.',
            schema(sid),
        ),
        'requestedReturn.cancel': (
            'Cancel one pending external requested return in this conversation before it fires.',
            schema({
                **sid,
                'id': {**string(200), 'minLength': 1},
                'expectedRevision': {'type': 'integer', 'minimum': 1},
            }, ['sessionId', 'id']),
        ),
    }


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace('+00:00', 'Z')


def _parse_return_at(value: Any) -> float:
    if type(value) is bool:
        raise ValueError('returnAt must be an ISO-8601 timestamp with timezone or epoch seconds.')
    if type(value) in (int, float):
        if not math.isfinite(value):
            raise ValueError('returnAt must be a finite timestamp.')
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError('returnAt must not be empty.')
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError('returnAt must be a valid ISO-8601 timestamp with timezone.') from exc
        if dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError('returnAt must include a timezone offset or Z (UTC).')
        return dt.timestamp()
    raise ValueError('returnAt must be an ISO-8601 timestamp with timezone or epoch seconds.')


def _validate_schedule_payload(payload: dict[str, Any], now: float) -> tuple[str, str, float, str]:
    request_id = payload.get('requestId')
    if not isinstance(request_id, str) or not REQUEST_ID_RE.fullmatch(request_id):
        raise ValueError('requestId must be 1..256 characters matching [A-Za-z0-9_.:-]+.')
    raw_purpose = payload.get('purpose')
    if not isinstance(raw_purpose, str) or not raw_purpose.strip():
        raise ValueError('purpose must be a non-empty string.')
    purpose = raw_purpose.strip()
    if len(purpose) > MAX_PURPOSE_LENGTH:
        raise ValueError(f'purpose must be at most {MAX_PURPOSE_LENGTH} characters.')

    after_seconds = payload.get('afterSeconds')
    return_at = payload.get('returnAt')
    if (after_seconds is not None) == (return_at is not None):
        raise ValueError('Provide exactly one of afterSeconds or returnAt.')
    if after_seconds is not None:
        if type(after_seconds) is not int or not (MIN_DELAY_SECONDS <= after_seconds <= MAX_DELAY_SECONDS):
            raise ValueError(
                f'afterSeconds must be an integer between {MIN_DELAY_SECONDS} and {MAX_DELAY_SECONDS} seconds.'
            )
        due_at = now + after_seconds
        timing_key: dict[str, Any] = {'afterSeconds': after_seconds}
    else:
        due_at = _parse_return_at(return_at)
        delta = due_at - now
        if delta < MIN_DELAY_SECONDS or delta > MAX_DELAY_SECONDS:
            raise ValueError(
                f'returnAt must be between {MIN_DELAY_SECONDS} and {MAX_DELAY_SECONDS} seconds from now.'
            )
        timing_key = {'returnAt': round(due_at, 3)}

    fp = hashlib.sha256(
        json.dumps({'purpose': purpose, 'timing': timing_key}, sort_keys=True, separators=(',', ':')).encode()
    ).hexdigest()
    return request_id, purpose, due_at, fp


def _row_dict(values: tuple[Any, ...]) -> dict[str, Any]:
    return dict(zip(_COLUMNS, values))


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': row['id'],
        'sessionId': row['session_id'],
        'participantId': row['participant_id'],
        'participantLabel': row['participant_label'],
        'requestId': row['request_id'],
        'purpose': row['purpose'],
        'dueAt': row['due_at'],
        'dueAtIso': _iso(row['due_at']),
        'createdAt': row['created_at'],
        'updatedAt': row['updated_at'],
        'interruptionRevision': row['interruption_revision'],
        'status': row['status'],
        'cancelledBy': row['cancelled_by'],
        'outcome': row['outcome'],
        'messageId': row['message_id'],
        'error': row['error'],
        'revision': row['revision'],
    }


def format_return_prompt(row: dict[str, Any]) -> str:
    return (
        f"[Requested return {row['id']}] Due at {_iso(row['due_at'])} — "
        f"Purpose: {row['purpose']}\n"
        "This is your scheduled requested return in this conversation (not a new message from the user). "
        "Reply only if something merits the user's attention; ending the turn with no reply stays silent."
    )


class ExternalReturns:
    """Durable host owner for external ACP requested returns."""

    def __init__(self, service, *, clock=time.time, interval: float = TICK_INTERVAL_SECONDS):
        self.service = service
        self.clock = clock
        self._interval = interval
        self._runner: asyncio.Task | None = None
        self._deliveries: set[asyncio.Task] = set()
        self._projected_ids: set[str] | None = None
        self._idle_stamp: tuple[int, int] | None = None
        self._next_due_at: float | None = None
        self._initialize_db()
        self._recover_delivering()
        self.sync()

    def _initialize_db(self) -> None:
        self.service.db.execute(
            """CREATE TABLE IF NOT EXISTS external_requested_returns (
                id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                participant_id TEXT NOT NULL,
                participant_label TEXT NOT NULL,
                request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                purpose TEXT NOT NULL,
                due_at REAL NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                interruption_revision INTEGER NOT NULL,
                status TEXT NOT NULL,
                cancelled_by TEXT,
                outcome TEXT,
                message_id TEXT,
                error TEXT,
                revision INTEGER NOT NULL DEFAULT 1,
                UNIQUE(session_id, participant_id, request_id)
            )"""
        )
        self.service.db.execute(
            'CREATE INDEX IF NOT EXISTS external_requested_returns_due ON external_requested_returns(status, due_at)'
        )
        self.service.db.execute(
            'CREATE INDEX IF NOT EXISTS external_requested_returns_session '
            'ON external_requested_returns(session_id, status, updated_at)'
        )
        self.service.db.commit()

    def _recover_delivering(self) -> None:
        """Interrupted deliveries stay failed and are never replayed on restart."""
        cursor = self.service.db.execute(
            """UPDATE external_requested_returns
                  SET status='failed',
                      error='Host restarted while this requested return was being delivered; it was not replayed.',
                      updated_at=?,
                      revision=revision + 1
                WHERE status='delivering'""",
            (float(self.clock()),),
        )
        if cursor.rowcount:
            self.service.db.commit()

    def start(self) -> None:
        if self._runner is None:
            self._runner = asyncio.create_task(self._loop())

    async def close(self) -> None:
        runner, self._runner = self._runner, None
        if runner is not None:
            runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)
        if self._deliveries:
            pending = list(self._deliveries)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            self._deliveries.clear()

    def _db_stamp(self) -> tuple[int, int] | None:
        db = self.service.db
        if db.in_transaction:
            return None
        return (
            db.execute('PRAGMA main.data_version').fetchone()[0],
            db.total_changes,
        )

    def _can_skip_idle_tick(self) -> bool:
        if self._idle_stamp is None:
            return False
        if self._next_due_at is not None and float(self.clock()) >= self._next_due_at:
            return False
        stamp = self._db_stamp()
        return stamp is not None and stamp == self._idle_stamp

    async def _loop(self) -> None:
        while not self.service.closed:
            try:
                if not self._can_skip_idle_tick():
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self._idle_stamp = None
            await asyncio.sleep(self._interval)

    def _rows_for_session(self, session_id: str, *, participant_id: str | None = None) -> list[dict[str, Any]]:
        scope_sql = 'session_id=? AND participant_id=?' if participant_id is not None else 'session_id=?'
        scope_params: tuple[Any, ...] = (session_id, participant_id) if participant_id is not None else (session_id,)
        active_rows = self.service.db.execute(
            f"SELECT {_SELECT_COLUMNS} FROM external_requested_returns "
            f"WHERE {scope_sql} AND status IN ('pending', 'delivering') "
            f"ORDER BY due_at ASC, created_at ASC",
            scope_params,
        ).fetchall()
        settled_rows = self.service.db.execute(
            f"SELECT {_SELECT_COLUMNS} FROM external_requested_returns "
            f"WHERE {scope_sql} AND status NOT IN ('pending', 'delivering') "
            f"ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (*scope_params, RECENT_SETTLED_LIMIT),
        ).fetchall()
        return [_row_dict(row) for row in active_rows] + [_row_dict(row) for row in settled_rows]

    def _get_row(self, return_id: str, session_id: str, *, participant_id: str | None = None) -> dict[str, Any] | None:
        scope_sql = 'id=? AND session_id=? AND participant_id=?' if participant_id is not None else 'id=? AND session_id=?'
        params: tuple[Any, ...] = (
            (return_id, session_id, participant_id) if participant_id is not None else (return_id, session_id)
        )
        raw = self.service.db.execute(
            f'SELECT {_SELECT_COLUMNS} FROM external_requested_returns WHERE {scope_sql}', params,
        ).fetchone()
        return _row_dict(raw) if raw is not None else None

    def _project_session(self, session: dict[str, Any], projected: list[dict[str, Any]]) -> bool:
        if session.get('requestedReturns', []) == projected:
            return False
        session['requestedReturns'] = projected
        return True

    def sync(self, session_ids: set[str] | None = None) -> set[str]:
        """Project bounded requested return state onto resident sessions."""
        index = self.service.projections.sessions(self.service._state)
        dirty: set[str] = set()
        if session_ids is not None:
            for sid in session_ids:
                session = index.by_id.get(sid)
                if session is None:
                    continue
                projected = [_public(row) for row in self._rows_for_session(sid)]
                if self._project_session(session, projected):
                    dirty.add(sid)
                if self._projected_ids is not None:
                    (self._projected_ids.add if projected else self._projected_ids.discard)(sid)
            return dirty

        with_rows = {
            row[0] for row in self.service.db.execute('SELECT DISTINCT session_id FROM external_requested_returns')
        }
        previous = self._projected_ids
        if previous is None:
            previous = {sid for sid, row in index.by_id.items() if row.get('requestedReturns')}
        for sid in with_rows | previous:
            session = index.by_id.get(sid)
            if session is None:
                continue
            projected = [_public(row) for row in self._rows_for_session(sid)] if sid in with_rows else []
            if self._project_session(session, projected):
                dirty.add(sid)
        self._projected_ids = with_rows
        return dirty

    def schedule(self, owner, access, payload: dict[str, Any]) -> dict[str, Any]:
        """Schedule one bounded requested return. Caller holds service.lock."""
        owner.require(access, 'externalReturns')
        session = self.service._session(access.session_id, hydrate=False)
        if not is_external(session) or is_shared(session):
            raise AppError('Requested returns currently require a direct agent conversation.', 409)

        now = float(self.clock())
        request_id, purpose, due_at, fp = _validate_schedule_payload(payload, now)

        existing_raw = self.service.db.execute(
            f'SELECT {_SELECT_COLUMNS} FROM external_requested_returns '
            'WHERE session_id=? AND participant_id=? AND request_id=?',
            (access.session_id, access.participant, request_id),
        ).fetchone()
        if existing_raw is not None:
            existing = _row_dict(existing_raw)
            if existing['fingerprint'] != fp:
                raise ValueError('This requestId was already used with different requested return parameters.')
            return {'requestedReturn': _public(existing), 'idempotent': True, 'limits': dict(LIMITS)}

        pending_count = self.service.db.execute(
            "SELECT COUNT(*) FROM external_requested_returns WHERE session_id=? AND status='pending'",
            (access.session_id,),
        ).fetchone()[0]
        if pending_count >= MAX_PENDING_PER_CONVERSATION:
            raise AppError(
                f'Up to {MAX_PENDING_PER_CONVERSATION} pending requested returns are allowed per conversation.',
                409,
            )

        binding = addressed(session, access.participant)
        participant_label = binding.get('label') or access.participant
        interruption_revision = int(session.get('interruptionRevision', 0))
        return_id = str(uuid.uuid4())
        self.service.db.execute(
            """INSERT INTO external_requested_returns (
                id, session_id, participant_id, participant_label, request_id,
                fingerprint, purpose, due_at, created_at, updated_at,
                interruption_revision, status, cancelled_by, outcome,
                message_id, error, revision
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, NULL, NULL, 1)""",
            (
                return_id, access.session_id, access.participant, participant_label,
                request_id, fp, purpose, due_at, now, now, interruption_revision,
            ),
        )
        self.service.db.commit()
        self.sync({access.session_id})
        self.service._publish_changes(sessions={access.session_id})
        saved = self._get_row(return_id, access.session_id, participant_id=access.participant)
        assert saved is not None
        return {'requestedReturn': _public(saved), 'idempotent': False, 'limits': dict(LIMITS)}

    def _list_response(self, session_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            'sessionId': session_id,
            'items': [_public(row) for row in rows],
            'pendingCount': sum(1 for row in rows if row['status'] == 'pending'),
            'limits': dict(LIMITS),
        }

    def list_for_agent(self, owner, access) -> dict[str, Any]:
        """List pending and recent settled requested returns for the calling agent. Caller holds service.lock."""
        owner.require(access, 'externalReturns')
        session = self.service._session(access.session_id, hydrate=False)
        if not is_external(session) or is_shared(session):
            raise AppError('Requested returns currently require a direct agent conversation.', 409)
        return self._list_response(
            access.session_id, self._rows_for_session(access.session_id, participant_id=access.participant),
        )

    def list_for_host(self, session_id: str) -> dict[str, Any]:
        """List pending and recent settled requested returns for a host caller. Caller holds service.lock."""
        self.service._session(session_id, hydrate=False)
        return self._list_response(session_id, self._rows_for_session(session_id))

    def cancel_by_agent(self, owner, access, return_id: str) -> dict[str, Any]:
        """Cancel one pending requested return owned by the calling agent. Caller holds service.lock."""
        owner.require(access, 'externalReturns')
        if not isinstance(return_id, str) or not return_id.strip():
            raise ValueError('Provide the requested return id to cancel.')
        return self._cancel_pending(
            access.session_id, return_id, participant_id=access.participant,
            cancelled_by='agent', publish=True,
        )

    def cancel_by_host(
        self,
        session_id: str,
        return_id: str,
        *,
        expected_revision: int | None = None,
        cancelled_by: str = 'human',
        publish: bool = True,
    ) -> dict[str, Any]:
        """Cancel one pending requested return from host actions. Caller holds service.lock."""
        self.service._session(session_id, hydrate=False)
        return self._cancel_pending(
            session_id, return_id, expected_revision=expected_revision,
            cancelled_by=cancelled_by, publish=publish,
        )

    def _cancel_pending(
        self,
        session_id: str,
        return_id: str,
        *,
        participant_id: str | None = None,
        expected_revision: int | None = None,
        cancelled_by: str,
        publish: bool,
    ) -> dict[str, Any]:
        row = self._get_row(return_id, session_id, participant_id=participant_id)
        if row is None:
            raise AppError('Requested return not found in this conversation.', 404)
        if expected_revision is not None and row['revision'] != expected_revision:
            raise AppError('This requested return changed. Refresh before cancelling it.', 409)
        if row['status'] != 'pending':
            raise AppError('This requested return is no longer pending.', 409)
        now = float(self.clock())
        cursor = self.service.db.execute(
            """UPDATE external_requested_returns
                  SET status='cancelled', cancelled_by=?, updated_at=?, revision=revision + 1
                WHERE id=? AND session_id=? AND status='pending'""",
            (cancelled_by, now, return_id, session_id),
        )
        if cursor.rowcount != 1:
            raise AppError('This requested return is no longer pending.', 409)
        if publish:
            self.service.db.commit()
        self.sync({session_id})
        if publish:
            self.service._publish_changes(sessions={session_id})
        updated = self._get_row(return_id, session_id, participant_id=participant_id)
        assert updated is not None
        return {'requestedReturn': _public(updated), 'limits': dict(LIMITS)}

    def cancel_pending_on_stop(self, session: dict[str, Any]) -> int:
        """Cancel pending requested returns when the user stops this conversation. Caller holds service.lock."""
        sid = session['id']
        cursor = self.service.db.execute(
            """UPDATE external_requested_returns
                  SET status='cancelled', cancelled_by='stop', updated_at=?, revision=revision + 1
                WHERE session_id=? AND status='pending'""",
            (float(self.clock()), sid),
        )
        if cursor.rowcount:
            self.sync({sid})
        return cursor.rowcount

    def _cancel_row_locked(self, row: dict[str, Any], cancelled_by: str, *, session_exists: bool) -> None:
        cursor = self.service.db.execute(
            """UPDATE external_requested_returns
                  SET status='cancelled', cancelled_by=?, updated_at=?, revision=revision + 1
                WHERE id=? AND status='pending'""",
            (cancelled_by, float(self.clock()), row['id']),
        )
        if cursor.rowcount == 1:
            self.service.db.commit()
            if session_exists:
                self.sync({row['session_id']})
                self.service._publish_changes(sessions={row['session_id']})

    def _settle_row_locked(
        self,
        row: dict[str, Any],
        *,
        status: str,
        outcome: str | None = None,
        message_id: str | None = None,
        cancelled_by: str | None = None,
        error: str | None = None,
    ) -> None:
        self.service.db.execute(
            """UPDATE external_requested_returns
                  SET status=?, outcome=?, message_id=?, cancelled_by=?, error=?,
                      updated_at=?, revision=revision + 1
                WHERE id=? AND status='delivering'""",
            (status, outcome, message_id, cancelled_by, error, float(self.clock()), row['id']),
        )
        self.service.db.commit()
        self.sync({row['session_id']})
        self.service._publish_changes(sessions={row['session_id']})

    def _eligible_session_locked(self, row: dict[str, Any]) -> dict[str, Any] | None:
        """Return hydrated session when due row can deliver now; cancel stale/unavailable rows; None to defer."""
        from .external_queue import busy as external_busy

        sid = row['session_id']
        try:
            session = self.service._session(sid, hydrate=True)
        except AppError:
            self._cancel_row_locked(row, 'archived', session_exists=False)
            return None
        if (not is_external(session) or is_shared(session)
                or session.get('archived') or session.get('historyManaged')
                or session.get('historyReadOnlyReason')
                or session.get('ownership', {}).get('status') in _READ_ONLY_OWNERSHIP):
            self._cancel_row_locked(row, 'archived', session_exists=True)
            return None
        if session.get('interruptionRevision', 0) != row['interruption_revision']:
            self._cancel_row_locked(row, 'stop', session_exists=True)
            return None
        try:
            _, selected, _ = self.service.external_conversations.selected(session, row['participant_id'])
        except (AppError, ValueError):
            self._cancel_row_locked(row, 'unavailable', session_exists=True)
            return None
        if selected.get('externalReturns') is not True:
            self._cancel_row_locked(row, 'unavailable', session_exists=True)
            return None
        if (external_busy(self.service, session)
                or (sid, row['participant_id']) in self.service.external_conversations.editing
                or bool(session.get('queuedMessages', {}).get('items'))
                or session.get('status') == 'unknown'
                or session.get('externalAgent', {}).get('status') == 'unknown'):
            return None
        return session

    async def tick(self) -> list[str]:
        """Evaluate due pending returns and deliver eligible ones without double-firing."""
        from .update_drain import held as update_held

        tasks: list[asyncio.Task] = []
        async with self.service.lock:
            self._idle_stamp = None
            self._next_due_at = None
            if (self.service.closed or self.service.external_conversations.closing
                    or update_held(self.service)):
                return []
            now = float(self.clock())
            before_stamp = self._db_stamp()
            due_rows = [
                _row_dict(raw)
                for raw in self.service.db.execute(
                    f"SELECT {_SELECT_COLUMNS} FROM external_requested_returns "
                    "WHERE status='pending' AND due_at <= ? ORDER BY due_at ASC, created_at ASC",
                    (now,),
                ).fetchall()
            ]
            if not due_rows:
                min_due = self.service.db.execute(
                    "SELECT min(due_at) FROM external_requested_returns WHERE status='pending'"
                ).fetchone()[0]
                after_stamp = self._db_stamp()
                if before_stamp is not None and after_stamp == before_stamp:
                    self._next_due_at = float(min_due) if min_due is not None else None
                    self._idle_stamp = after_stamp
                return []
            claimed_sessions: set[str] = set()
            for row in due_rows:
                sid = row['session_id']
                if sid in claimed_sessions:
                    continue
                session = self._eligible_session_locked(row)
                if session is None:
                    continue
                cursor = self.service.db.execute(
                    """UPDATE external_requested_returns
                          SET status='delivering', updated_at=?, revision=revision + 1
                        WHERE id=? AND status='pending'""",
                    (now, row['id']),
                )
                if cursor.rowcount != 1:
                    continue
                self.service.db.commit()
                turn = self.service.external_conversations.begin_requested_return(session, row)
                task = asyncio.create_task(self._deliver_turn(row, turn))
                turn.task = task
                self._deliveries.add(task)
                task.add_done_callback(self._deliveries.discard)
                tasks.append(task)
                self.sync({sid})
                self.service._publish_changes(sessions={sid}, globals={'view'})
                claimed_sessions.add(sid)

        if not tasks:
            return []
        results = await asyncio.gather(*tasks, return_exceptions=True)
        return [item for item in results if isinstance(item, str)]

    async def _deliver_turn(self, row: dict[str, Any], turn: Any) -> str:
        prompt_text = format_return_prompt(row)
        try:
            outcome = await self.service.external_conversations.run_requested_return(
                row['session_id'], prompt_text, turn,
            )
        except asyncio.CancelledError:
            uncertain = bool(getattr(turn, 'dispatched', False))
            async with self.service.lock:
                if uncertain:
                    self._settle_row_locked(
                        row,
                        status='failed',
                        error='Delivery was interrupted before confirmation; it was not replayed.',
                    )
                else:
                    self._settle_row_locked(row, status='cancelled', cancelled_by='stop')
            raise
        async with self.service.lock:
            self._settle_row_locked(
                row,
                status=outcome['status'],
                outcome=outcome.get('outcome'),
                message_id=outcome.get('messageId'),
                cancelled_by=outcome.get('cancelledBy'),
                error=outcome.get('error'),
            )
        return row['id']
