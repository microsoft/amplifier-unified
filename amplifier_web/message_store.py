"""Keyed SQLite storage for session ``messages`` lists (messageProjection == 1).

Replaces monolithic immutable JSON blob rewrites of ``session['messages']`` into
``artifacts/`` on every active-turn save and cold retirement with per-row keyed
SQLite storage, verified integrity hashes, and bounded SQLite reverse-window
paging.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
from typing import Any

from .saved_message_window import MAX_BYTES, MAX_RECORD, RAW_LIMIT
from .transcript_window import _OBJECT_LIMIT, _Invalid, _bounded_json

_LOG = logging.getLogger(__name__)
PROJECTION_VERSION = 1
ROW_COUNT_THRESHOLD = 100
TEXT_BYTES_THRESHOLD = 16_000
_WINDOW_CHUNK_ROWS = 32
_DEFAULT_MAX_SCAN_ROWS = 100_000
_TAMPER_ERROR = 'The saved display payload changed. Its files were preserved.'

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


def should_externalize(messages: Any) -> bool:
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
        'CREATE TABLE IF NOT EXISTS session_message_incarnations ('
        'session_id TEXT PRIMARY KEY, next_incarnation INTEGER NOT NULL DEFAULT 1)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS session_message_meta ('
        'session_id TEXT PRIMARY KEY, incarnation INTEGER NOT NULL, '
        'generation INTEGER NOT NULL DEFAULT 1, row_count INTEGER NOT NULL DEFAULT 0)'
    )
    db.execute(
        'CREATE TABLE IF NOT EXISTS session_message_rows ('
        'session_id TEXT NOT NULL, seq INTEGER NOT NULL, message_id TEXT, '
        'row_hash TEXT NOT NULL, byte_len INTEGER NOT NULL, value TEXT NOT NULL, '
        'PRIMARY KEY (session_id, seq))'
    )
    db.execute(
        'CREATE INDEX IF NOT EXISTS session_message_rows_by_id '
        'ON session_message_rows(session_id, message_id) WHERE message_id IS NOT NULL'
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


def _hash_bytes(encoded: bytes) -> str:
    return hashlib.blake2b(encoded, digest_size=16).hexdigest()


def _encode_checked(row: Any) -> tuple[str, int, str]:
    if _contains_resource_ref(row):
        raise ValueError('SQLite message rows cannot contain embedded $resource references.')
    text = json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    encoded = text.encode('utf-8')
    return text, len(encoded), _hash_bytes(encoded)


def _verify_stored_bytes(text: str, byte_len: int, row_hash: str) -> bytes:
    if not isinstance(text, str) or type(byte_len) is not int or not isinstance(row_hash, str):
        raise ValueError(_TAMPER_ERROR)
    encoded = text.encode('utf-8')
    if len(encoded) != byte_len or _hash_bytes(encoded) != row_hash:
        raise ValueError(_TAMPER_ERROR)
    return encoded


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
    try:
        if not _table_exists(db, 'session_message_meta'):
            raise ValueError('Message records belong to a different owner or unsupported format.')
        row = db.execute(
            'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
            (sid,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    if row is None or row[0] != incarnation:
        raise ValueError('Message records belong to a different owner or unsupported format.')
    if expected_generation is not None and row[1] != expected_generation:
        raise ValueError('Saved message records changed during selection.')
    return sid, row


def current_generation(db, reference, *, owner=None) -> int:
    _, header = _verify_header(db, reference, owner=owner)
    return int(header[1])


def reference_identity(db, reference, *, owner=None, expected_generation: int | None = None) -> str:
    """Stable immutable token for a SQLite message reference at its current generation."""
    sid, header = _verify_header(db, reference, owner=owner, expected_generation=expected_generation)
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
    existing_rows = {
        seq: (row_hash, byte_len, val)
        for seq, row_hash, byte_len, val in db.execute(
            'SELECT seq, row_hash, byte_len, value FROM session_message_rows WHERE session_id=?',
            (session_id,),
        ).fetchall()
    }
    new_count = len(encoded_rows)
    upserts = []
    for seq, mid, row_hash, byte_len, text in encoded_rows:
        stored = existing_rows.get(seq)
        if stored is not None:
            stored_hash, stored_len, stored_val = stored
            if stored_hash == row_hash and stored_len == byte_len and stored_val == text:
                continue
        upserts.append((session_id, seq, mid, row_hash, byte_len, text))
    changed = bool(upserts)
    if upserts:
        db.executemany(
            'INSERT OR REPLACE INTO session_message_rows('
            'session_id, seq, message_id, row_hash, byte_len, value) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            upserts,
        )
    deleted = db.execute(
        'DELETE FROM session_message_rows WHERE session_id=? AND seq >= ?',
        (session_id, new_count),
    ).rowcount
    if deleted > 0:
        changed = True
    if changed or old_count != new_count:
        db.execute(
            'UPDATE session_message_meta SET generation=?, row_count=? WHERE session_id=?',
            (generation + 1, new_count, session_id),
        )
    _bump_storage_layout_v3(db)
    return _make_reference(session_id, incarnation, new_count)


def sync_messages(db, session_id: str, messages: list, *, existing_ref: dict | None = None) -> dict:
    """Diff-sync ``messages`` into SQLite inside the caller's enclosing transaction."""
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
    try:
        rows = db.execute(
            'SELECT seq, byte_len, row_hash, value FROM session_message_rows WHERE session_id=? ORDER BY seq',
            (sid,),
        ).fetchall()
        after = db.execute(
            'SELECT incarnation, generation, row_count FROM session_message_meta WHERE session_id=?',
            (sid,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    if after is None or after[0] != incarnation or after[1] != generation:
        raise ValueError('Saved message records changed during selection.')
    if len(rows) != expected_count or any(seq != idx for idx, (seq, _, _, _) in enumerate(rows)):
        raise ValueError('Saved message records are incomplete or out of sequence.')
    result = []
    for _, byte_len, row_hash, text in rows:
        encoded = _verify_stored_bytes(text, byte_len, row_hash)
        try:
            result.append(json.loads(encoded))
        except json.JSONDecodeError as exc:
            raise ValueError(_TAMPER_ERROR) from exc
    return result


def read_rows_by_id(db, reference, identities, *, owner=None, expected_generation: int | None = None) -> list:
    """Read only the requested saved rows through the message ID index."""
    sid, _ = _verify_header(db, reference, owner=owner, expected_generation=expected_generation)
    marks = ','.join('?' * len(identities))
    try:
        rows = db.execute(
            'SELECT byte_len, row_hash, value FROM session_message_rows '
            f'WHERE session_id=? AND message_id IN ({marks})',
            (sid, *identities),
        ).fetchall()
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    return [json.loads(_verify_stored_bytes(text, byte_len, row_hash)) for byte_len, row_hash, text in rows]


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
    inline_rows: tuple[tuple[int, int, str, str], ...] | None = None

    @property
    def identity(self) -> str:
        return f'sqlite-messages:{self.session_id}:{self.incarnation}:{self.generation}'

    @property
    def signature(self) -> tuple:
        return ('sqlite', self.session_id, self.incarnation, self.generation, self.row_count)


def detach(db, reference, *, owner=None, expected_generation: int | None = None) -> SqliteMessageSource:
    """Capture an off-thread readable handle on the owner thread."""
    sid, header = _verify_header(db, reference, owner=owner, expected_generation=expected_generation)
    incarnation, generation, row_count = int(header[0]), int(header[1]), int(header[2])
    path = _db_file_path(db)
    if path is not None:
        return SqliteMessageSource(
            db_path=path, session_id=sid, incarnation=incarnation,
            generation=generation, row_count=row_count, inline_rows=None,
        )
    try:
        rows = tuple(
            (int(seq), int(byte_len), row_hash, text)
            for seq, byte_len, row_hash, text in db.execute(
                'SELECT seq, byte_len, row_hash, value FROM session_message_rows '
                'WHERE session_id=? ORDER BY seq',
                (sid,),
            ).fetchall()
        )
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    if len(rows) != row_count or any(seq != idx for idx, (seq, _, _, _) in enumerate(rows)):
        raise ValueError('Saved message records are incomplete or out of sequence.')
    return SqliteMessageSource(
        db_path=None, session_id=sid, incarnation=incarnation,
        generation=generation, row_count=row_count, inline_rows=rows,
    )


def detach_for_session(db, session) -> SqliteMessageSource | None:
    """Owner- and generation-fenced SQLite message handle for a session record."""
    reference = dict.get(session, '_coldFields', {}).get('messages')
    if not is_sqlite_reference(reference):
        return None
    return detach(
        db,
        reference,
        owner=dict.get(session, 'id'),
        expected_generation=getattr(session, '_sqlite_messages_generation', None),
    )


def identity_for_session(db, session) -> str | None:
    """Owner- and generation-fenced identity token for a cold message reference."""
    reference = dict.get(session, '_coldFields', {}).get('messages')
    if not isinstance(reference, dict):
        return None
    if is_sqlite_reference(reference):
        return reference_identity(
            db,
            reference,
            owner=dict.get(session, 'id'),
            expected_generation=getattr(session, '_sqlite_messages_generation', None),
        )
    return reference.get('$resource')


def _open_readonly(db_path: str) -> sqlite3.Connection:
    try:
        return sqlite3.connect(Path(db_path).as_uri() + '?mode=ro', uri=True, timeout=5)
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc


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
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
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


def iter_detached_rows(
    source: SqliteMessageSource,
    *,
    max_scan_bytes: int | None = MAX_BYTES,
    max_rows: int = _DEFAULT_MAX_SCAN_ROWS,
) -> Iterator[dict]:
    """Bounded, integrity-checked row-by-row streaming scan of a detached SQLite source.

    Pins one SQLite MVCC read snapshot (``BEGIN``) across header check, aggregate
    budget check, and ordered cursor iteration so concurrent writers cannot tear
    metadata vs body sizes, then verifies the live header again after ending the
    snapshot. Set ``max_scan_bytes=None`` for callers that stream arbitrary-size
    histories (media alias discovery and chat reference qualification).
    """
    if source.row_count > max_rows:
        raise ValueError('Saved message scan exceeds the row budget.')
    if source.db_path is None:
        if source.inline_rows is None:
            raise ValueError('Saved message records are unavailable.')
        if len(source.inline_rows) != source.row_count:
            raise ValueError('Saved message records are incomplete or out of sequence.')
        scanned = 0
        for expected_seq, (seq, byte_len, row_hash, text) in enumerate(source.inline_rows):
            if seq != expected_seq:
                raise ValueError('Saved message records are incomplete or out of sequence.')
            if type(byte_len) is not int or byte_len < 0:
                raise ValueError(_TAMPER_ERROR)
            scanned += byte_len
            if max_scan_bytes is not None and scanned > max_scan_bytes:
                raise ValueError('Saved message scan exceeds the byte budget.')
            encoded = _verify_stored_bytes(text, byte_len, row_hash)
            try:
                row = json.loads(encoded)
            except json.JSONDecodeError as exc:
                raise ValueError(_TAMPER_ERROR) from exc
            yield row
        return

    con = _open_readonly(source.db_path)
    try:
        con.execute('BEGIN')
        _check_live_header(con, source)
        stats = con.execute(
            'SELECT COUNT(*), COALESCE(SUM(byte_len), 0), '
            'COALESCE(SUM(LENGTH(CAST(value AS BLOB))), 0) '
            'FROM session_message_rows WHERE session_id=?',
            (source.session_id,),
        ).fetchone()
        count, total_bytes, actual_bytes = int(stats[0]), int(stats[1]), int(stats[2])
        if count != source.row_count:
            raise ValueError('Saved message records are incomplete or out of sequence.')
        if count > max_rows:
            raise ValueError('Saved message scan exceeds the row budget.')
        if max_scan_bytes is not None and (total_bytes > max_scan_bytes or actual_bytes > max_scan_bytes):
            raise ValueError('Saved message scan exceeds the byte budget.')

        next_seq = 0
        scanned = 0
        cursor = con.execute(
            'SELECT seq, byte_len, row_hash, value FROM session_message_rows '
            'WHERE session_id=? ORDER BY seq',
            (source.session_id,),
        )
        for seq, byte_len, row_hash, text in cursor:
            if seq != next_seq:
                raise ValueError('Saved message records are incomplete or out of sequence.')
            next_seq += 1
            if type(byte_len) is not int or byte_len < 0:
                raise ValueError(_TAMPER_ERROR)
            scanned += byte_len
            if max_scan_bytes is not None and scanned > max_scan_bytes:
                raise ValueError('Saved message scan exceeds the byte budget.')
            encoded = _verify_stored_bytes(text, byte_len, row_hash)
            try:
                row = json.loads(encoded)
            except json.JSONDecodeError as exc:
                raise ValueError(_TAMPER_ERROR) from exc
            yield row
        if next_seq != source.row_count:
            raise ValueError('Saved message records are incomplete or out of sequence.')
        # End the pinned MVCC snapshot and re-verify against the latest committed header.
        con.rollback()
        _check_live_header(con, source)
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    finally:
        con.close()


def _fetch_window_batch(
    con, source: SqliteMessageSource, end: int, fetch_limit: int, byte_budget: int, examined_so_far: int,
) -> list[tuple[int, int, str, str | None]]:
    """Two-phase metadata-then-body fetch inside a pinned SQLite read snapshot."""
    if source.db_path is None:
        if source.inline_rows is None:
            raise ValueError('Saved message records are unavailable.')
        start = max(0, end - fetch_limit)
        return [
            (seq, byte_len, row_hash, text if byte_len <= MAX_RECORD else None)
            for seq, byte_len, row_hash, text in reversed(source.inline_rows[start:end])
        ]
    meta_rows = con.execute(
        'SELECT seq, byte_len, LENGTH(CAST(value AS BLOB)), row_hash '
        'FROM session_message_rows '
        'WHERE session_id=? AND seq < ? ORDER BY seq DESC LIMIT ?',
        (source.session_id, end, fetch_limit),
    ).fetchall()
    if not meta_rows:
        return []
    wanted_seqs: list[int] = []
    selected_meta: list[tuple[int, int, str]] = []
    used = 0
    for idx, (seq, byte_len, actual_len, row_hash) in enumerate(meta_rows):
        seq_i = int(seq)
        blen = int(byte_len) if type(byte_len) is int else -1
        alen = int(actual_len) if type(actual_len) is int else -1
        if blen < 0 or alen != blen:
            raise ValueError(_TAMPER_ERROR)
        eff = min(blen, MAX_RECORD + 1)
        if (examined_so_far + idx) > 0 and used + eff > byte_budget:
            break
        selected_meta.append((seq_i, blen, row_hash))
        used += eff
        if blen <= MAX_RECORD:
            wanted_seqs.append(seq_i)
    bodies: dict[int, str] = {}
    if wanted_seqs:
        marks = ','.join('?' * len(wanted_seqs))
        for seq, text in con.execute(
            f'SELECT seq, CASE WHEN LENGTH(CAST(value AS BLOB)) <= ? THEN value ELSE NULL END '
            f'FROM session_message_rows '
            f'WHERE session_id=? AND seq IN ({marks})',
            [MAX_RECORD, source.session_id, *wanted_seqs],
        ).fetchall():
            bodies[int(seq)] = text
    return [
        (seq_i, blen, row_hash, bodies.get(seq_i) if blen <= MAX_RECORD else None)
        for seq_i, blen, row_hash in selected_meta
    ]


def _parse_window_end(
    source: SqliteMessageSource, signer, session_id: str, revision: str, before: str | None,
) -> int:
    if before is None:
        return source.row_count
    try:
        cursor = signer._parse(before)
    except (_Invalid, ValueError, TypeError):
        raise ValueError('The saved message cursor is no longer valid.') from None
    if (not isinstance(cursor, dict)
            or cursor.get('kind') != 'saved-sqlite'
            or cursor.get('revision') != revision
            or cursor.get('sessionId') != session_id
            or type(cursor.get('end')) is not int
            or not 0 <= cursor['end'] <= source.row_count):
        raise ValueError('The saved messages changed. Refresh before paging.')
    return cursor['end']


def _decode_window_row(
    seq: int, byte_len: int, row_hash: str, text: str | None,
) -> tuple[dict | None, dict | None]:
    if type(byte_len) is not int or byte_len < 0:
        raise ValueError(_TAMPER_ERROR)
    if byte_len > MAX_RECORD or text is None:
        return None, {'start': seq, 'end': seq + 1, 'reason': 'record_limit'}
    encoded = _verify_stored_bytes(text, byte_len, row_hash)
    value = _bounded_json(encoded)
    if value is _OBJECT_LIMIT:
        return None, {'start': seq, 'end': seq + 1, 'reason': 'object_limit'}
    if (not isinstance(value, dict)
            or not isinstance(value.get('id'), str)
            or not 0 < len(value['id']) <= 200):
        raise ValueError('Invalid saved message identity.')
    return value, None


def _scan_window_rows(
    con, source: SqliteMessageSource, end: int, limit: int, contiguous: bool,
) -> tuple[list[dict], list[dict], int, int]:
    selected: list[dict] = []
    gaps: list[dict] = []
    scanned_bytes = 0
    examined = 0
    cursor_end = end
    while cursor_end > 0 and len(selected) < limit and examined < RAW_LIMIT:
        remaining_examined = RAW_LIMIT - examined
        chunk_size = max(1, min(remaining_examined, limit - len(selected) + 4, _WINDOW_CHUNK_ROWS))
        remaining_bytes = MAX_BYTES - scanned_bytes
        if examined > 0 and remaining_bytes <= 0:
            break
        batch = _fetch_window_batch(con, source, cursor_end, chunk_size, max(remaining_bytes, 0), examined)
        if not batch:
            if examined > 0:
                break
            raise ValueError('Saved message records are incomplete or out of sequence.')
        expected_seq = cursor_end - 1
        stopped = False
        for seq, byte_len, row_hash, text in batch:
            if seq != expected_seq:
                raise ValueError('Saved message records are incomplete or out of sequence.')
            expected_seq -= 1
            effective_bytes = min(byte_len, MAX_RECORD + 1) if isinstance(byte_len, int) and byte_len >= 0 else 0
            if examined > 0 and scanned_bytes + effective_bytes > MAX_BYTES:
                stopped = True
                break
            value, gap = _decode_window_row(seq, byte_len, row_hash, text)
            examined += 1
            scanned_bytes += effective_bytes
            cursor_end = seq
            if gap is not None:
                gaps.append(gap)
                if contiguous:
                    stopped = True
                    break
            else:
                selected.append(value)
            if len(selected) >= limit or examined >= RAW_LIMIT:
                stopped = True
                break
        if stopped:
            break
    return selected, gaps, cursor_end, scanned_bytes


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
    """Bounded O(limit) reverse-window reader over SQLite ``session_message_rows``."""
    if source.session_id != session_id:
        raise ValueError('Message records belong to a different owner or unsupported format.')
    revision = _digest([
        session_id, source.identity, fence,
        source.incarnation, source.generation, source.row_count,
    ])
    end = _parse_window_end(source, signer, session_id, revision, before)

    con = _open_readonly(source.db_path) if source.db_path is not None else None
    try:
        if con is not None:
            con.execute('BEGIN')
            _check_live_header(con, source)
        selected, gaps, cursor_end, scanned_bytes = _scan_window_rows(
            con, source, end, limit, contiguous,
        )
        if con is not None:
            # End the pinned MVCC snapshot and re-verify against the latest committed header.
            con.rollback()
            _check_live_header(con, source)
    except sqlite3.Error as exc:
        raise ValueError('Saved message records are unavailable.') from exc
    finally:
        if con is not None:
            con.close()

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
        'coverage': {
            'kind': 'saved-web',
            'validation': 'window',
            'historyComplete': False,
            'scannedBytes': scanned_bytes,
            'rangeStart': cursor_end,
            'rangeEnd': end,
        },
        'unavailableRanges': gaps,
    }
