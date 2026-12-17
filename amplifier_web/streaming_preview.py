"""Ephemeral streaming text buffer and idempotent SQLite crash-recovery preview.

Decouples high-frequency assistant.delta / external agent_message_chunk updates
from durable session blobs (state_records / view.json / artifacts):
  - In-memory chunks accumulate in list[str] per active stream (no quadratic
    re-concatenation across batched deltas).
  - SQLite table `streaming_preview` stores optional crash-recovery previews
    keyed by `session_id` with an explicit `stream_id` identity.
  - Checkpoints happen promptly on the first chunk and at most every
    CHECKPOINT_INTERVAL_S (2.0 s) thereafter, plus on explicit flush/close.
  - Terminal durable commits (assistant.message, settle_stream, stop, error,
    history_revision, external finish, session delete) delete the preview row
    in the SAME SQLite transaction.
  - Startup recovery checks `stream_id` idempotency against `session['messages']`
    so a completed or already-settled response can NEVER resurrect after a crash.
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass, field


CHECKPOINT_INTERVAL_S = 2.0

STREAMING_FIELDS = ('streaming', 'streamingId', 'streamingInputId')


def initialize(db) -> None:
    db.execute(
        '''CREATE TABLE IF NOT EXISTS streaming_preview (
            session_id TEXT PRIMARY KEY,
            stream_id TEXT NOT NULL,
            input_id TEXT,
            text TEXT NOT NULL,
            updated_at REAL NOT NULL
        )'''
    )


def has_any_rows(db) -> bool:
    try:
        return db.execute('SELECT 1 FROM streaming_preview LIMIT 1').fetchone() is not None
    except sqlite3.Error:
        return False


def upsert_preview(db, session_id: str, stream_id: str, text: str, *, input_id: str | None = None,
                   updated_at: float | None = None) -> None:
    """Stage a preview upsert in the caller's active SQLite transaction (never commits)."""
    db.execute(
        '''INSERT INTO streaming_preview(session_id, stream_id, input_id, text, updated_at)
           VALUES(?, ?, ?, ?, ?)
           ON CONFLICT(session_id) DO UPDATE SET
               stream_id=excluded.stream_id,
               input_id=excluded.input_id,
               text=excluded.text,
               updated_at=excluded.updated_at''',
        (session_id, stream_id, input_id, text, time.time() if updated_at is None else updated_at),
    )


def delete_preview(db, session_id: str) -> None:
    """Delete one session's preview inside the caller's transaction (never commits)."""
    db.execute('DELETE FROM streaming_preview WHERE session_id=?', (session_id,))


def delete_sessions(db, session_ids) -> None:
    """Batch-delete preview rows for finished/deleted sessions (O(1) when table empty)."""
    ids = tuple(session_ids)
    if not ids or not has_any_rows(db):
        return
    db.executemany('DELETE FROM streaming_preview WHERE session_id=?', ((sid,) for sid in ids))


def sync_durable_commit(db, sessions_by_id: dict, admitted_ids, deleted_ids=()) -> None:
    """Synchronize streaming_preview inside a durable _save() transaction (never commits).

    - Deleted sessions and admitted sessions with no active stream have their
      preview rows deleted atomically alongside the durable commit.
    - Admitted sessions that still have an active stream (e.g. mid-stream tool
      event) keep their preview up to date in the same transaction.
    """
    to_delete = set(deleted_ids)
    for sid in admitted_ids:
        if sid in to_delete:
            continue
        session = sessions_by_id.get(sid)
        if session is None:
            to_delete.add(sid)
            continue
        text = dict.get(session, 'streaming')
        stream_id = dict.get(session, 'streamingId')
        if isinstance(text, str) and text and isinstance(stream_id, str) and stream_id:
            upsert_preview(
                db, sid, stream_id, text,
                input_id=dict.get(session, 'streamingInputId'),
            )
        else:
            to_delete.add(sid)
    if to_delete:
        delete_sessions(db, to_delete)


def load_all(db) -> dict[str, dict]:
    try:
        rows = db.execute(
            'SELECT session_id, stream_id, input_id, text, updated_at FROM streaming_preview'
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {
        sid: {
            'sessionId': sid,
            'streamId': stream_id,
            'inputId': input_id,
            'text': text,
            'updatedAt': updated_at,
        }
        for sid, stream_id, input_id, text, updated_at in rows
    }


def _already_recorded(session: dict, stream_id: str) -> bool:
    """True if a message with this exact stream_id is already persisted in messages."""
    # Check resident messages (cold messages are only hydrated if needed; an active
    # crashed stream typically has few messages or the preview row itself triggers
    # a one-time startup check for that single crashed session only).
    messages = session.get('messages') or ()
    return any(isinstance(msg, dict) and msg.get('streamId') == stream_id for msg in messages)


def restore_on_startup(db, sessions: list[dict]) -> set[str]:
    """Restore crashed-mid-stream previews onto sessions before settle_stream() runs.

    Returns the set of session IDs whose stale or consumed preview rows should
    be deleted once startup recovery commits. Completed/already-settled
    streamIds are strictly ignored so a finished response can never resurrect.
    """
    previews = load_all(db)
    if not previews:
        return set()
    by_id = {row['id']: row for row in sessions if isinstance(row, dict) and 'id' in row}
    consumed = set()
    for sid, preview in previews.items():
        consumed.add(sid)
        session = by_id.get(sid)
        if session is None:
            continue
        stream_id = preview['streamId']
        text = preview['text']
        if not text or not stream_id:
            continue
        if _already_recorded(session, stream_id):
            # Idempotent ignore: final or interrupted message already landed!
            continue
        existing_text = dict.get(session, 'streaming')
        if isinstance(existing_text, str) and len(existing_text) >= len(text):
            continue
        session['streaming'] = text
        session['streamingId'] = stream_id
        if preview['inputId']:
            session['streamingInputId'] = preview['inputId']
        else:
            session.pop('streamingInputId', None)
    return consumed


def strip_streaming_fields(value: dict) -> dict:
    """Remove ephemeral streaming fields from a session dict copy before durable serialization."""
    if not any(key in value for key in STREAMING_FIELDS):
        return value
    return {k: v for k, v in value.items() if k not in STREAMING_FIELDS}


@dataclass
class _SessionStream:
    stream_id: str
    input_id: str | None = None
    chunks: list[str] = field(default_factory=list)
    version: int = 0
    checkpointed_stream_id: str | None = None
    checkpointed_version: int = -1
    last_checkpoint_at: float = 0.0


class StreamBuffers:
    """Per-service in-memory chunk buffer + checkpoint cadence tracker."""

    def __init__(self, *, checkpoint_interval: float = CHECKPOINT_INTERVAL_S) -> None:
        self.checkpoint_interval = checkpoint_interval
        self._streams: dict[str, _SessionStream] = {}

    def append(self, session: dict, chunk: str, *, input_id: str | None = None) -> str:
        """Append chunk to session's live stream buffer and keep session fields current."""
        sid = session['id']
        stream_id = session.setdefault('streamingId', str(uuid.uuid4()))
        if input_id:
            session['streamingInputId'] = input_id
        effective_input = session.get('streamingInputId')
        entry = self._streams.get(sid)
        if entry is None or entry.stream_id != stream_id:
            prior = session.get('streaming', '')
            chunks = [prior] if prior else []
            entry = _SessionStream(stream_id=stream_id, input_id=effective_input, chunks=chunks)
            self._streams[sid] = entry
        else:
            entry.input_id = effective_input
        if chunk:
            entry.chunks.append(chunk)
        entry.version += 1
        # Compact into a single joined string on read/update while keeping list
        # accumulation available for multi-chunk batches.
        if len(entry.chunks) > 1:
            joined = ''.join(entry.chunks)
            entry.chunks = [joined]
        else:
            joined = entry.chunks[0] if entry.chunks else ''
        session['streaming'] = joined
        return joined

    def append_batch(self, session: dict, chunks: list[str], *, input_id: str | None = None) -> str:
        """Append multiple chunks in one O(N) join instead of quadratic per-chunk concat."""
        if not chunks:
            return session.get('streaming', '')
        combined = ''.join(chunks) if len(chunks) > 1 else chunks[0]
        return self.append(session, combined, input_id=input_id)

    def clear(self, session_id: str) -> None:
        self._streams.pop(session_id, None)

    def needs_checkpoint(self, session_id: str, *, now: float | None = None) -> bool:
        """True on first chunk of a stream or once checkpoint_interval has elapsed."""
        entry = self._streams.get(session_id)
        if entry is None:
            return True
        if entry.checkpointed_stream_id != entry.stream_id:
            return True
        if entry.version == entry.checkpointed_version:
            return False
        current = time.monotonic() if now is None else now
        return (current - entry.last_checkpoint_at) >= self.checkpoint_interval

    def next_checkpoint_due(self, session_id: str, *, loop_now: float, mono_now: float | None = None) -> float:
        entry = self._streams.get(session_id)
        if entry is None or entry.checkpointed_stream_id != entry.stream_id:
            return loop_now
        current = time.monotonic() if mono_now is None else mono_now
        remaining = max(0.0, self.checkpoint_interval - (current - entry.last_checkpoint_at))
        return loop_now + remaining

    def mark_checkpointed(self, session_ids, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        for sid in session_ids:
            entry = self._streams.get(sid)
            if entry is not None:
                entry.checkpointed_stream_id = entry.stream_id
                entry.checkpointed_version = entry.version
                entry.last_checkpoint_at = current
