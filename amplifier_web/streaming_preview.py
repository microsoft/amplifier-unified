"""Ephemeral streaming checkpoint cadence and idempotent SQLite crash-recovery preview.

Decouples high-frequency assistant.delta / external agent_message_chunk updates
from durable session blobs (state_records / view.json / artifacts):
  - SQLite table `streaming_preview` stores optional crash-recovery previews
    keyed by `(session_id, stream_id)`.
  - Checkpoints happen promptly on the first chunk and at most every
    CHECKPOINT_INTERVAL_S (2.0 s) thereafter, plus on explicit flush/close.
  - Terminal durable commits (assistant.message, settle_stream, stop, error,
    history_revision, external finish, session delete) delete preview rows for
    the session in the SAME SQLite transaction.
  - Startup recovery checks `stream_id` idempotency against `session['messages']`
    so a completed or already-settled response can NEVER resurrect after a crash.
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass


CHECKPOINT_INTERVAL_S = 2.0


def _is_missing_table(exc: sqlite3.Error) -> bool:
    return 'no such table' in str(exc).lower()


def initialize(db) -> None:
    db.execute(
        '''CREATE TABLE IF NOT EXISTS streaming_preview (
            session_id TEXT NOT NULL,
            stream_id TEXT NOT NULL,
            input_id TEXT,
            text TEXT NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (session_id, stream_id)
        )'''
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS streaming_preview_by_session ON streaming_preview(session_id)'
    )


def has_any_rows(db) -> bool:
    try:
        return db.execute('SELECT 1 FROM streaming_preview LIMIT 1').fetchone() is not None
    except sqlite3.OperationalError as exc:
        if _is_missing_table(exc):
            return False
        raise


def upsert_preview(
    db,
    session_id: str,
    stream_id: str,
    text: str,
    *,
    input_id: str | None = None,
    updated_at: float | None = None,
) -> None:
    """Stage a preview upsert in the caller's active SQLite transaction (never commits)."""
    db.execute(
        '''INSERT INTO streaming_preview(session_id, stream_id, input_id, text, updated_at)
           VALUES(?, ?, ?, ?, ?)
           ON CONFLICT(session_id, stream_id) DO UPDATE SET
               input_id=excluded.input_id,
               text=excluded.text,
               updated_at=excluded.updated_at''',
        (session_id, stream_id, input_id, text, time.time() if updated_at is None else updated_at),
    )


def delete_sessions(db, session_ids) -> None:
    """Batch-delete preview rows for finished/deleted sessions (O(1) when table empty)."""
    ids = tuple(session_ids)
    if not ids or not has_any_rows(db):
        return
    db.executemany('DELETE FROM streaming_preview WHERE session_id=?', ((sid,) for sid in ids))


def sync_durable_commit(db, sessions_by_id: dict, admitted_ids, deleted_ids=()) -> None:
    """Synchronize streaming_preview inside a durable _save() transaction (never commits).

    - Deleted sessions and admitted sessions with no active stream have all
      preview rows for that session deleted atomically alongside the durable commit.
    - Admitted sessions that still have an active stream keep their exact
      (session_id, stream_id) preview up to date and purge any superseded stream_id.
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
            if has_any_rows(db):
                db.execute(
                    'DELETE FROM streaming_preview WHERE session_id=? AND stream_id!=?',
                    (sid, stream_id),
                )
            upsert_preview(
                db, sid, stream_id, text,
                input_id=dict.get(session, 'streamingInputId'),
            )
        else:
            to_delete.add(sid)
    if to_delete:
        delete_sessions(db, to_delete)


def load_all(db) -> dict[str, list[dict]]:
    """Return all saved preview rows grouped by session_id, oldest first."""
    try:
        rows = db.execute(
            'SELECT session_id, stream_id, input_id, text, updated_at '
            'FROM streaming_preview ORDER BY updated_at ASC'
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if _is_missing_table(exc):
            return {}
        raise
    grouped: dict[str, list[dict]] = {}
    for sid, stream_id, input_id, text, updated_at in rows:
        grouped.setdefault(sid, []).append({
            'sessionId': sid,
            'streamId': stream_id,
            'inputId': input_id,
            'text': text,
            'updatedAt': updated_at,
        })
    return grouped


def _already_recorded(session: dict, stream_id: str) -> bool:
    """True if a message with this exact stream_id is already persisted in messages."""
    messages = session.get('messages') or ()
    return any(isinstance(msg, dict) and msg.get('streamId') == stream_id for msg in messages)


def restore_on_startup(db, sessions: list[dict]) -> set[str]:
    """Restore crashed-mid-stream previews onto sessions before settle_stream() runs.

    Returns the set of session IDs whose stale or consumed preview rows should
    be deleted once startup recovery commits. Completed/already-settled
    streamIds are strictly ignored so a finished response can never resurrect.
    """
    grouped = load_all(db)
    if not grouped:
        return set()
    by_id = {row['id']: row for row in sessions if isinstance(row, dict) and 'id' in row}
    consumed = set()
    for sid, previews in grouped.items():
        consumed.add(sid)
        session = by_id.get(sid)
        if session is None:
            continue
        unsettled = [
            p for p in previews
            if p['text'] and p['streamId'] and not _already_recorded(session, p['streamId'])
        ]
        if not unsettled:
            continue
        # If multiple previews exist (e.g. crash right after an input switch),
        # settle earlier streams first and leave the latest on session for startup settle_stream().
        if len(unsettled) > 1:
            from .service import settle_stream
            for earlier in unsettled[:-1]:
                session['streaming'] = earlier['text']
                session['streamingId'] = earlier['streamId']
                if earlier['inputId']:
                    session['streamingInputId'] = earlier['inputId']
                else:
                    session.pop('streamingInputId', None)
                settle_stream(session)
        latest = unsettled[-1]
        existing_text = dict.get(session, 'streaming')
        if isinstance(existing_text, str) and len(existing_text) >= len(latest['text']):
            continue
        session['streaming'] = latest['text']
        session['streamingId'] = latest['streamId']
        if latest['inputId']:
            session['streamingInputId'] = latest['inputId']
        else:
            session.pop('streamingInputId', None)
    return consumed


@dataclass
class _SessionStream:
    stream_id: str
    version: int = 0
    checkpointed_stream_id: str | None = None
    checkpointed_version: int = -1
    last_checkpoint_at: float = 0.0


class StreamBuffers:
    """Per-service streaming mutation & checkpoint cadence tracker."""

    def __init__(self, *, checkpoint_interval: float = CHECKPOINT_INTERVAL_S) -> None:
        self.checkpoint_interval = checkpoint_interval
        self._streams: dict[str, _SessionStream] = {}

    def append(self, session: dict, chunk: str, *, input_id: str | None = None) -> str:
        """Append chunk directly onto session['streaming'] and track checkpoint version."""
        sid = session['id']
        stream_id = session.setdefault('streamingId', str(uuid.uuid4()))
        if input_id:
            session['streamingInputId'] = input_id
        current = session.get('streaming', '')
        updated = current + chunk if chunk else current
        session['streaming'] = updated
        entry = self._streams.get(sid)
        if entry is None or entry.stream_id != stream_id:
            entry = _SessionStream(stream_id=stream_id)
            self._streams[sid] = entry
        entry.version += 1
        return updated

    def clear(self, session_id: str) -> None:
        self._streams.pop(session_id, None)

    def is_dirty(self, session_id: str) -> bool:
        """True if this session has uncheckpointed streaming deltas."""
        entry = self._streams.get(session_id)
        if entry is None:
            return False
        return entry.checkpointed_stream_id != entry.stream_id or entry.version != entry.checkpointed_version

    def needs_checkpoint(self, session_id: str, *, now: float | None = None) -> bool:
        """True on first chunk of a stream or once checkpoint_interval has elapsed while dirty."""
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
        remaining = max(0.05, self.checkpoint_interval - (current - entry.last_checkpoint_at))
        return loop_now + remaining

    def mark_checkpointed(self, session_ids, *, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        for sid in session_ids:
            entry = self._streams.get(sid)
            if entry is not None:
                entry.checkpointed_stream_id = entry.stream_id
                entry.checkpointed_version = entry.version
                entry.last_checkpoint_at = current
