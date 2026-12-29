"""Keyed SQLite storage for session ``messages`` lists (messageProjection == 1).

Replaces monolithic immutable JSON blob rewrites of ``session['messages']`` into
``artifacts/`` on every active-turn save and cold retirement with per-row keyed
SQLite storage and O(limit) SQLite reverse-window paging.

Schema (inside ``app.sqlite3``):
    session_message_incarnations(session_id TEXT PRIMARY KEY, next_incarnation INTEGER)
    session_message_meta(session_id TEXT PRIMARY KEY, incarnation INTEGER,
                         generation INTEGER, row_count INTEGER)
    session_message_rows(session_id TEXT, seq INTEGER, message_id TEXT,
                         row_hash TEXT, byte_len INTEGER, value TEXT,
                         PRIMARY KEY (session_id, seq))

Design invariants (matching ``worker_store.py`` & ``execution_store.py``):
1. All mutations execute inside the caller's enclosing SQLite transaction (never
   calling ``db.commit()`` or ``db.executescript()`` here) so message rows,
   metadata, and the session manifest commit or roll back atomically.
2. Any message containing an embedded ``$resource`` reference is rejected with
   ``ValueError`` so artifact reachability GC never needs to scan
   ``session_message_rows`` for nested resource pointers. Callers fall back to
   legacy resource storage cleanly.
3. Monotonic ``incarnation`` per session prevents stale references from ever
   reading rows belonging to a newer incarnation after delete/re-import.
4. ``generation`` bumps on any row/count change; detached readers and snapshots
   re-verify ``(incarnation, generation, row_count)`` before and after reading so
   interleaved commits never tear a page or list.
5. Writing into ``session_message_*`` bumps ``storage_layout`` to version 3 inside
   the same transaction so older releases that predate ``messageProjection == 1``
   fail loud instead of misinterpreting the manifest.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .saved_message_window import MAX_BYTES, MAX_RECORD
from .transcript_window import _bounded_json

_LOG = logging.getLogger(__name__)
PROJECTION_VERSION = 1
ROW_COUNT_THRESHOLD = 100
TEXT_BYTES_THRESHOLD = 16_000

_ENABLED_VALUES = frozenset({'', 'sqlite', '1', 'true', 'on', 'enabled'})
_DISABLED_VALUES = frozenset({'json', '0', 'false', 'off', 'legacy', 'disabled'})
_ENABLED_OVERRIDE: bool | None = None


def set_enabled(value: bool | None) -> None:
    """Test helper to override SQLite message storage without mutating os.environ."""
    global _ENABLED_OVERRIDE
    _ENABLED_OVERRIDE = value


def use_sqlite_messages() -> bool:
    """Default on; set ``AMPLIFIER_MESSAGE_STORE=json`` (or 0/false/off) to opt out."""
    if _ENABLED_OVERRIDE is not None:
        return _ENABLED_OVERRIDE
    raw = os.environ.get('AMPLIFIER_MESSAGE_STORE', '').strip().lower()
    if raw in _DISABLED_VALUES:
        return False
    if raw not in _ENABLED_VALUES:
        _LOG.warning("Unrecognized AMPLIFIER_MESSAGE_STORE=%r; defaulting to 'sqlite'.", raw)
    return True


def is_sqlite_reference(reference: Any) -> bool:
    return (
        isinstance(reference, dict)
        and reference.get('messageProjection') == PROJECTION_VERSION
        and isinstance(reference.get('$sqliteMessages'), str)
        and bool(reference['$sqliteMessages'])
    )


def should_externalize(messages: list) -> bool:
    """Same threshold as legacy resource externalization for ``session['messages']``."""
    if not isinstance(messages, list):
        return False
    if len(messages) > ROW_COUNT_THRESHOLD:
        return True
    total = 0
    for message in messages:
        if isinstance(message, dict):
            text = message.get('text')
            if isinstance(text, str):
                total += len(text)
                if total >= TEXT_BYTES_THRESHOLD:
                    return True
    return False


def initialize(db) -> None:
    """Create keyed SQLite message tables when absent (without implicit commit)."""
    db.execute(
        '''
        CREATE TABLE IF NOT EXISTS session_message_incarnations (
            session_id TEXT PRIMARY KEY,
            next_incarnation INTEGER NOT NULL DEFAULT 1
        )
        '''
    )
    db.execute(
        '''
        CREATE TABLE IF NOT EXISTS session_message_meta (
            session_id TEXT PRIMARY KEY,
            incarnation INTEGER NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            row_count INTEGER NOT NULL DEFAULT 0
        )
        '''
    )
    db.execute(
        '''
        CREATE TABLE IF NOT EXISTS session_message_rows (
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            message_id TEXT,
            row_hash TEXT NOT NULL,
            byte_len INTEGER NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (session_id, seq)
        )
        '''
    )
    db.execute(
        '''
        CREATE INDEX IF NOT EXISTS session_message_rows_by_id
            ON session_message_rows(session_id, message_id)
            WHERE message_id IS NOT NULL
        '''
    )


def _table_exists(db, name: str) -> bool:
    return db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def has_any_rows(db) -> bool:
    if not _table_exists(db, 'session_message_meta'):
        return False
    return db.execute('SELECT 1 FROM session_message_meta LIMIT 1').fetchone() is not None


def _ensure_tables(db) -> None:
    if not _table_exists(db, 'session_message_meta'):
        initialize(db)


def _bump_storage_layout_v3(db) -> None:
    if not _table_exists(db, 'storage_layout'):
        db.execute('CREATE TABLE storage_layout(version INTEGER NOT NULL)')
        db.execute('INSERT INTO storage_layout VALUES (3)')
        return
    row = db.execute('SELECT MAX(version) FROM storage_layout').fetchone()
    current = int(row[0]) if row and row[0] is not None else 0
    if current < 3:
        db.execute('DELETE FROM storage_layout')
        db.execute('INSERT INTO storage_layout VALUES (3)')


def _contains_resource_ref(value: Any) -> bool:
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if '$resource' in item:
                return True
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return False


def _encode_checked(row: Any) -> tuple[str, int, str]:
    if _contains_resource_ref(row):
        raise ValueError('SQLite message rows cannot contain embedded $resource references.')
    text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    encoded = text.encode('utf-8')
    digest = hashlib.blake2b(encoded, digest_size=16).hexdigest()
    return text, len(encoded), digest


def _next_incarnation(db, sid: str) -> int:
    row = db.execute(
        'SELECT next_incarnation FROM session_message_incarnations WHERE session_id=?', (sid,)
    ).fetchone()
    incarnation = int(row[0]) if row is not None else 1
    db.execute(
        'INSERT OR REPLACE INTO session_message_incarnations(session_id, next_incarnation) VALUES (?, ?)',
        (sid, incarnation + 1),
    )
    return incarnation


def _verify_header(db, reference, *, owner=None, expected_generation: int | None = None):
    if not is_sqlite_reference(reference):
        raise ValueError('Invalid SQLite message reference.')
    sid = reference['$sqliteMessages']
    if owner is not None and sid != owner:
        raise ValueError('Message records belong to a different owner or unsupported format.')
    incarnation = reference.get('incarnation')
    if type(incarnation) is not int or incarnation <= 0:
        raise ValueError('Message records require a valid incarnation.')
    if not _table_exists(db, 'session_message_meta'):
        raise ValueError('Message records belong to a different owner or unsupported format.')
    row = db.execute(
        'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if row is None or row[0] != incarnation:
        raise ValueError('Message records belong to a different owner or unsupported format.')
    if expected_generation is not None and row[1] != expected_generation:
        raise ValueError('Saved message records changed during selection.')
    return sid, row


def current_generation(db, reference, *, owner=None) -> int:
    _, header = _verify_header(db, reference, owner=owner)
    return int(header[1])


def reference_identity(db, reference, *, owner=None) -> str:
    """Stable immutable token for a SQLite message reference at its current generation."""
    sid, header = _verify_header(db, reference, owner=owner)
    return f'sqlite-messages:{sid}:{header[0]}:{header[1]}'


def _make_reference(sid: str, incarnation: int, row_count: int) -> dict:
    return {
        '$sqliteMessages': sid,
        'incarnation': incarnation,
        'messageProjection': PROJECTION_VERSION,
        'count': row_count,
    }


def delete_session(db, session_id: str) -> None:
    if not session_id or not has_any_rows(db):
        return
    db.execute('DELETE FROM session_message_rows WHERE session_id=?', (session_id,))
    db.execute('DELETE FROM session_message_meta WHERE session_id=?', (session_id,))


def delete_sessions(db, session_ids) -> None:
    ids = [sid for sid in session_ids if sid]
    if not ids or not has_any_rows(db):
        return
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ','.join('?' * len(chunk))
        db.execute(f'DELETE FROM session_message_rows WHERE session_id IN ({placeholders})', chunk)
        db.execute(f'DELETE FROM session_message_meta WHERE session_id IN ({placeholders})', chunk)


def _sync_in_place(db, session_id: str, meta, encoded_rows: list) -> dict:
    incarnation, generation, old_count = meta
    existing_hashes = dict(db.execute(
        'SELECT seq, row_hash FROM session_message_rows WHERE session_id=?',
        (session_id,),
    ).fetchall())
    new_count = len(encoded_rows)
    upserts = [
        (session_id, seq, mid, row_hash, byte_len, text)
        for seq, mid, row_hash, byte_len, text in encoded_rows
        if existing_hashes.get(seq) != row_hash
    ]
    changed = bool(upserts)
    if upserts:
        db.executemany(
            'INSERT OR REPLACE INTO session_message_rows('
            'session_id, seq, message_id, row_hash, byte_len, value) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            upserts,
        )
    if old_count > new_count:
        db.execute(
            'DELETE FROM session_message_rows WHERE session_id=? AND seq >= ?',
            (session_id, new_count),
        )
        changed = True
    if changed or old_count != new_count:
        db.execute(
            'UPDATE session_message_meta SET generation=?, row_count=? WHERE session_id=?',
            (generation + 1, new_count, session_id),
        )
    _bump_storage_layout_v3(db)
    return _make_reference(session_id, incarnation, new_count)


def sync_messages(db, session_id: str, messages: list, *, existing_ref: dict | None = None) -> dict:
    """Diff-sync ``messages`` into SQLite inside the caller's enclosing transaction.

    Only modified, added, or truncated rows are written. Unchanged rows incur
    zero SQLite writes and preserve the existing incarnation & generation.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('Message records require a valid session ID.')
    if not isinstance(messages, list):
        raise TypeError('Message records must be a list.')
    _ensure_tables(db)

    encoded_rows = []
    for seq, row in enumerate(messages):
        text, byte_len, row_hash = _encode_checked(row)
        mid = row.get('id') if isinstance(row, dict) and isinstance(row.get('id'), str) else None
        encoded_rows.append((seq, mid, row_hash, byte_len, text))

    meta = db.execute(
        'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
        (session_id,),
    ).fetchone()
    can_reuse = meta is not None and (
        existing_ref is None
        or (
            is_sqlite_reference(existing_ref)
            and existing_ref['$sqliteMessages'] == session_id
            and existing_ref.get('incarnation') == meta[0]
        )
    )
    if can_reuse:
        return _sync_in_place(db, session_id, meta, encoded_rows)

    incarnation = _next_incarnation(db, session_id)
    db.execute('DELETE FROM session_message_rows WHERE session_id=?', (session_id,))
    if encoded_rows:
        db.executemany(
            'INSERT INTO session_message_rows('
            'session_id, seq, message_id, row_hash, byte_len, value) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            [(session_id, seq, mid, row_hash, byte_len, text)
             for seq, mid, row_hash, byte_len, text in encoded_rows],
        )
    db.execute(
        'INSERT OR REPLACE INTO session_message_meta('
        'session_id, incarnation, generation, row_count) VALUES (?, ?, 1, ?)',
        (session_id, incarnation, len(encoded_rows)),
    )
    _bump_storage_layout_v3(db)
    return _make_reference(session_id, incarnation, len(encoded_rows))


def load_messages(db, reference, *, owner=None, expected_generation: int | None = None) -> list:
    sid, header = _verify_header(db, reference, owner=owner, expected_generation=expected_generation)
    incarnation, generation, expected_count = header[0], header[1], header[2]
    rows = db.execute(
        'SELECT seq, value FROM session_message_rows WHERE session_id=? ORDER BY seq',
        (sid,),
    ).fetchall()
    after = db.execute(
        'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if after is None or after[0] != incarnation or after[1] != generation:
        raise ValueError('Saved message records changed during selection.')
    if len(rows) != expected_count or any(seq != idx for idx, (seq, _) in enumerate(rows)):
        raise ValueError('Saved message records are incomplete or out of sequence.')
    return [json.loads(text) for _, text in rows]


def matches_messages(db, reference, messages: list, *, owner=None) -> bool:
    try:
        return load_messages(db, reference, owner=owner) == messages
    except ValueError:
        return False


def _db_file_path(db) -> str | None:
    try:
        for _, name, filename in db.execute('PRAGMA database_list').fetchall():
            if name == 'main' and filename:
                return str(Path(filename).resolve())
    except sqlite3.Error:
        return None
    return None


@dataclass(frozen=True)
class SqliteMessageSource:
    """Detached, worker-thread-safe handle to a SQLite message projection."""
    db_path: str | None
    session_id: str
    incarnation: int
    generation: int
    row_count: int
    inline_rows: tuple[tuple[int, int, str], ...] | None = None

    @property
    def identity(self) -> str:
        return f'sqlite-messages:{self.session_id}:{self.incarnation}:{self.generation}'

    @property
    def signature(self) -> tuple:
        return ('sqlite', self.session_id, self.incarnation, self.generation, self.row_count)


def detach(db, reference, *, owner=None) -> SqliteMessageSource:
    """Capture an off-thread readable handle on the owner thread."""
    sid, header = _verify_header(db, reference, owner=owner)
    incarnation, generation, row_count = int(header[0]), int(header[1]), int(header[2])
    path = _db_file_path(db)
    if path is not None:
        return SqliteMessageSource(
            db_path=path, session_id=sid, incarnation=incarnation,
            generation=generation, row_count=row_count, inline_rows=None,
        )
    rows = tuple(
        (int(seq), int(byte_len), text)
        for seq, byte_len, text in db.execute(
            'SELECT seq, byte_len, value FROM session_message_rows WHERE session_id=? ORDER BY seq',
            (sid,),
        ).fetchall()
    )
    if len(rows) != row_count or any(seq != idx for idx, (seq, _, _) in enumerate(rows)):
        raise ValueError('Saved message records are incomplete or out of sequence.')
    return SqliteMessageSource(
        db_path=None, session_id=sid, incarnation=incarnation,
        generation=generation, row_count=row_count, inline_rows=rows,
    )


def _open_readonly(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=5)


def detached_signature(source: SqliteMessageSource) -> tuple:
    """Live signature check for an off-thread ``SqliteMessageSource``."""
    if source.db_path is None:
        return source.signature
    con = _open_readonly(source.db_path)
    try:
        row = con.execute(
            'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
            (source.session_id,),
        ).fetchone()
        if row is None:
            raise ValueError('Saved message records are unavailable.')
        return ('sqlite', source.session_id, int(row[0]), int(row[1]), int(row[2]))
    finally:
        con.close()


def _digest(value) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()
    ).hexdigest()[:16]


def _check_live_header(con, source: SqliteMessageSource) -> None:
    row = con.execute(
        'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
        (source.session_id,),
    ).fetchone()
    if (row is None or row[0] != source.incarnation
            or row[1] != source.generation or row[2] != source.row_count):
        raise ValueError('Saved message records changed during selection.')


def load_detached_rows(source: SqliteMessageSource) -> list:
    """Read all rows from a detached ``SqliteMessageSource`` with generation fencing."""
    if source.db_path is None:
        if source.inline_rows is None:
            raise ValueError('Saved message records are unavailable.')
        return [json.loads(text) for _, _, text in source.inline_rows]
    con = _open_readonly(source.db_path)
    try:
        _check_live_header(con, source)
        rows = con.execute(
            'SELECT seq, value FROM session_message_rows WHERE session_id=? ORDER BY seq',
            (source.session_id,),
        ).fetchall()
        _check_live_header(con, source)
        if len(rows) != source.row_count or any(seq != idx for idx, (seq, _) in enumerate(rows)):
            raise ValueError('Saved message records are incomplete or out of sequence.')
        return [json.loads(text) for _, text in rows]
    finally:
        con.close()


def _fetch_window_rows(
    source: SqliteMessageSource, end: int, fetch_limit: int,
) -> list[tuple[int, int, str]]:
    if source.db_path is None:
        if source.inline_rows is None:
            raise ValueError('Saved message records are unavailable.')
        start = max(0, end - fetch_limit)
        return list(reversed(source.inline_rows[start:end]))
    con = _open_readonly(source.db_path)
    try:
        _check_live_header(con, source)
        rows = con.execute(
            'SELECT seq, byte_len, value FROM session_message_rows '
            'WHERE session_id=? AND seq < ? ORDER BY seq DESC LIMIT ?',
            (source.session_id, end, fetch_limit),
        ).fetchall()
        _check_live_header(con, source)
        return [(int(seq), int(byte_len), text) for seq, byte_len, text in rows]
    finally:
        con.close()


def _parse_window_end(source: SqliteMessageSource, signer, session_id: str, revision: str, before: str | None) -> int:
    if before is None:
        return source.row_count
    try:
        cursor = signer._parse(before)
    except (ValueError, TypeError):
        raise ValueError('The saved message cursor is no longer valid.') from None
    if (cursor.get('kind') != 'saved-sqlite'
            or cursor.get('revision') != revision
            or cursor.get('sessionId') != session_id
            or type(cursor.get('end')) is not int
            or not 0 <= cursor['end'] <= source.row_count):
        raise ValueError('The saved messages changed. Refresh before paging.')
    return cursor['end']


def _decode_window_row(seq: int, byte_len: int, text: str) -> tuple[dict | None, dict | None]:
    if byte_len > MAX_RECORD:
        return None, {'index': seq, 'reason': 'oversized', 'bytes': byte_len}
    try:
        value = _bounded_json(text)
    except (ValueError, json.JSONDecodeError):
        return None, {'index': seq, 'reason': 'corrupt', 'bytes': byte_len}
    if not isinstance(value, dict):
        return None, {'index': seq, 'reason': 'corrupt', 'bytes': byte_len}
    return value, None


def read_detached_window(
    source: SqliteMessageSource,
    signer,
    *,
    session_id: str,
    fence,
    before: str | None = None,
    limit: int = 100,
    contiguous: bool = False,
) -> dict:
    """O(limit) reverse-window reader over SQLite ``session_message_rows``."""
    revision = _digest([
        session_id, source.identity, fence,
        source.incarnation, source.generation, source.row_count,
    ])
    end = _parse_window_end(source, signer, session_id, revision, before)

    selected: list[dict] = []
    gaps: list[dict] = []
    used = 0
    cursor_end = end
    while cursor_end > 0 and len(selected) < limit:
        chunk_size = max(1, min(limit - len(selected) + 4, 128))
        batch = _fetch_window_rows(source, cursor_end, chunk_size)
        if not batch:
            raise ValueError('Saved message records are incomplete or out of sequence.')
        expected_seq = cursor_end - 1
        stopped = False
        for seq, byte_len, text in batch:
            if seq != expected_seq:
                raise ValueError('Saved message records are incomplete or out of sequence.')
            expected_seq -= 1
            value, gap = _decode_window_row(seq, byte_len, text)
            if gap is not None:
                gaps.append(gap)
                cursor_end = seq
                if contiguous:
                    stopped = True
                    break
                continue
            if selected and used + byte_len > MAX_BYTES:
                stopped = True
                break
            selected.append(value)
            used += byte_len
            cursor_end = seq
            if len(selected) >= limit:
                stopped = True
                break
        if stopped:
            break

    selected.reverse()
    gaps.reverse()
    has_earlier = cursor_end > 0
    token = (
        signer._token({
            'kind': 'saved-sqlite',
            'revision': revision,
            'sessionId': session_id,
            'end': cursor_end,
        })
        if has_earlier
        else None
    )
    return {
        'items': selected,
        'mode': 'cursor',
        'before': token,
        'hasEarlier': has_earlier,
        'total': None,
        'offset': None,
        'scope': 'recent',
        'revision': revision,
        'windowKey': _digest([revision, cursor_end, end]),
        'coverage': {'kind': 'saved-web', 'historyComplete': False},
        'unavailableRanges': gaps,
    }
