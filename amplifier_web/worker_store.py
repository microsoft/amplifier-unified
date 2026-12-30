"""Keyed SQLite storage for session worker lists (workerProjection == 1).

Externalizes multi-megabyte ``session['workers']`` arrays out of ``view.json``
and ``$viewPayload`` into two indexed SQLite tables (``session_worker_meta`` and
``session_worker_rows``) committed atomically with ``state_records``.

Design invariants (matching ``execution_store.py``):
- Never calls ``db.commit()``; every write participates in the caller's ACID
  transaction and rolls back atomically on failure.
- Diff-syncs by ``(seq, row_hash)`` so updating 1 of 200 workers writes 1 row
  (~500 B) instead of rewriting a multi-megabyte ``view.json`` + artifact blob,
  and an unchanged workers list performs 0 SQLite writes.
- Rejects any embedded ``$resource`` reference in the exact serialized JSON so
  GC never needs to scan ``session_worker_rows``.
- Keeps ``generation`` in ``session_worker_meta`` (not in the cold reference)
  so worker updates do not churn ``state_records`` unless counts change.
- Retains monotonic ``incarnation`` counters in ``session_worker_incarnations``
  across deletions so recreated sessions never reuse an old incarnation.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os

from . import resource_files

_LOG = logging.getLogger(__name__)
ACTIVE_WORKER_STATUSES = frozenset({'working', 'running', 'starting', 'queued', 'pending', 'stopping'})
EXTERNALIZE_MIN_ROWS = 8
EXTERNALIZE_MIN_BYTES = 8192

# Keyed SQLite worker store is enabled by default (writes bump storage_layout to
# >= 2; SQLite messageProjection == 1 bumps storage_layout to 3).
_ENABLED_VALUES = frozenset({'', 'sqlite', '1', 'true', 'on', 'enabled'})
_DISABLED_VALUES = frozenset({'json', '0', 'false', 'off', 'legacy', 'disabled'})
_ENABLED_OVERRIDE: bool | None = None


def use_sqlite_workers() -> bool:
    if _ENABLED_OVERRIDE is not None:
        return _ENABLED_OVERRIDE
    raw = os.environ.get('AMPLIFIER_WORKER_STORE', '').strip().lower()
    if raw in _DISABLED_VALUES:
        return False
    if raw not in _ENABLED_VALUES:
        _LOG.warning("Unrecognized AMPLIFIER_WORKER_STORE=%r; defaulting to 'sqlite'.", raw)
    return True


def set_enabled(value: bool | None) -> None:
    global _ENABLED_OVERRIDE
    _ENABLED_OVERRIDE = value


def is_sqlite_reference(reference) -> bool:
    return (
        isinstance(reference, dict)
        and reference.get('workerProjection') == 1
        and isinstance(reference.get('$sqliteWorkers'), str)
        and bool(reference['$sqliteWorkers'])
    )


def should_externalize(workers) -> bool:
    if not isinstance(workers, list) or not workers:
        return False
    if len(workers) >= EXTERNALIZE_MIN_ROWS:
        return True
    from .cold_display import json_bytes_at_least
    return json_bytes_at_least(workers, EXTERNALIZE_MIN_BYTES, separators=(',', ':'))


def initialize(db) -> None:
    db.execute(
        '''CREATE TABLE IF NOT EXISTS session_worker_incarnations (
            session_id TEXT PRIMARY KEY,
            next_incarnation INTEGER NOT NULL DEFAULT 1
        )'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS session_worker_meta (
            session_id TEXT PRIMARY KEY,
            incarnation INTEGER NOT NULL,
            generation INTEGER NOT NULL DEFAULT 1,
            row_count INTEGER NOT NULL DEFAULT 0,
            active_count INTEGER NOT NULL DEFAULT 0
        )'''
    )
    db.execute(
        '''CREATE TABLE IF NOT EXISTS session_worker_rows (
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            worker_id TEXT,
            row_hash TEXT NOT NULL,
            byte_len INTEGER NOT NULL,
            value TEXT NOT NULL,
            PRIMARY KEY (session_id, seq)
        )'''
    )
    db.execute(
        '''CREATE INDEX IF NOT EXISTS session_worker_rows_by_id
            ON session_worker_rows(session_id, worker_id) WHERE worker_id IS NOT NULL'''
    )


def _ensure_tables(db) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_worker_meta'").fetchone():
        initialize(db)


def has_any_rows(db) -> bool:
    """Fast O(1) presence check so flag-off saves incur zero overhead."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_worker_meta'").fetchone():
        return False
    return db.execute('SELECT 1 FROM session_worker_meta LIMIT 1').fetchone() is not None


def _bump_storage_layout_v2(db) -> None:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='storage_layout'").fetchone():
        db.execute('CREATE TABLE storage_layout(version INTEGER NOT NULL)')
        db.execute('INSERT INTO storage_layout VALUES (2)')
        return
    row = db.execute('SELECT MAX(version) FROM storage_layout').fetchone()
    current = int(row[0]) if row and row[0] is not None else 0
    if current < 2:
        db.execute('DELETE FROM storage_layout')
        db.execute('INSERT INTO storage_layout VALUES (2)')


def _encode_checked(row) -> tuple[str, int, str]:
    text = json.dumps(row, ensure_ascii=False, separators=(',', ':'))
    if '"$resource"' in text:
        decoded = json.loads(text)
        if any(True for _ in resource_files.references(decoded)):
            raise ValueError('SQLite worker records cannot contain embedded $resource references.')
    raw = text.encode('utf-8')
    digest = hashlib.blake2b(raw, digest_size=16).hexdigest()
    return text, len(raw), digest


def _next_incarnation(db, sid: str) -> int:
    row = db.execute(
        'SELECT next_incarnation FROM session_worker_incarnations WHERE session_id=?', (sid,)
    ).fetchone()
    incarnation = int(row[0]) if row is not None else 1
    db.execute(
        'INSERT OR REPLACE INTO session_worker_incarnations(session_id, next_incarnation) VALUES (?, ?)',
        (sid, incarnation + 1),
    )
    return incarnation


def _verify_header(db, reference, *, owner=None, expected_generation: int | None = None):
    if not is_sqlite_reference(reference):
        raise ValueError('Invalid SQLite worker reference.')
    sid = reference['$sqliteWorkers']
    if owner is not None and sid != owner:
        raise ValueError('Worker records belong to a different owner or unsupported format.')
    incarnation = reference.get('incarnation')
    if type(incarnation) is not int or incarnation <= 0:
        raise ValueError('Worker records require a valid incarnation.')
    row = db.execute(
        'SELECT incarnation, generation, row_count, active_count '
        'FROM session_worker_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if row is None or row[0] != incarnation:
        raise ValueError('Worker records belong to a different owner or unsupported format.')
    if expected_generation is not None and row[1] != expected_generation:
        raise ValueError('Saved worker records changed during selection.')
    return sid, row


def current_generation(db, reference, *, owner=None) -> int:
    _, header = _verify_header(db, reference, owner=owner)
    return int(header[1])


def _make_reference(sid: str, incarnation: int, row_count: int, active_count: int) -> dict:
    return {
        '$sqliteWorkers': sid,
        'incarnation': incarnation,
        'workerProjection': 1,
        'count': row_count,
        'activeCount': active_count,
    }


def delete_session(db, session_id: str) -> None:
    if not session_id or not has_any_rows(db):
        return
    db.execute('DELETE FROM session_worker_rows WHERE session_id=?', (session_id,))
    db.execute('DELETE FROM session_worker_meta WHERE session_id=?', (session_id,))


def delete_sessions(db, session_ids) -> None:
    ids = [sid for sid in session_ids if sid]
    if not ids or not has_any_rows(db):
        return
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        placeholders = ','.join('?' * len(chunk))
        db.execute(f'DELETE FROM session_worker_rows WHERE session_id IN ({placeholders})', chunk)
        db.execute(f'DELETE FROM session_worker_meta WHERE session_id IN ({placeholders})', chunk)


def sync_workers(db, session_id: str, workers: list, *, existing_ref: dict | None = None) -> dict:
    """Diff-sync ``workers`` into SQLite inside the caller's enclosing transaction.

    Only modified, added, or truncated rows are written. Unchanged rows incur
    zero SQLite writes and preserve the existing incarnation & generation.
    """
    if not isinstance(session_id, str) or not session_id:
        raise ValueError('Worker records require a valid session ID.')
    if not isinstance(workers, list):
        raise ValueError('Worker records must be a list.')
    _ensure_tables(db)

    encoded_rows = []
    active_count = 0
    for seq, row in enumerate(workers):
        text, byte_len, row_hash = _encode_checked(row)
        wid = row.get('id') if isinstance(row, dict) and isinstance(row.get('id'), str) else None
        status = row.get('status') if isinstance(row, dict) else None
        if isinstance(status, str) and status in ACTIVE_WORKER_STATUSES:
            active_count += 1
        encoded_rows.append((seq, wid, row_hash, byte_len, text))

    # Reuse existing incarnation in-place when meta already exists for this session
    # (either matching existing_ref or updating current owned rows).
    meta = db.execute(
        'SELECT incarnation, generation, row_count, active_count '
        'FROM session_worker_meta WHERE session_id=?',
        (session_id,),
    ).fetchone()

    if meta is not None and (
        existing_ref is None or (
            is_sqlite_reference(existing_ref)
            and existing_ref['$sqliteWorkers'] == session_id
            and existing_ref.get('incarnation') == meta[0]
        )
    ):
        incarnation, generation, old_count, old_active = meta
        existing_hashes = dict(db.execute(
            'SELECT seq, row_hash FROM session_worker_rows WHERE session_id=?',
            (session_id,),
        ).fetchall())
        new_count = len(encoded_rows)
        changed = False
        upserts = []
        for seq, wid, row_hash, byte_len, text in encoded_rows:
            if existing_hashes.get(seq) != row_hash:
                upserts.append((session_id, seq, wid, row_hash, byte_len, text))
        if upserts:
            db.executemany(
                'INSERT OR REPLACE INTO session_worker_rows('
                'session_id, seq, worker_id, row_hash, byte_len, value) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                upserts,
            )
            changed = True
        if old_count > new_count:
            db.execute(
                'DELETE FROM session_worker_rows WHERE session_id=? AND seq >= ?',
                (session_id, new_count),
            )
            changed = True
        if changed or old_count != new_count or old_active != active_count:
            db.execute(
                'UPDATE session_worker_meta SET generation=?, row_count=?, active_count=? '
                'WHERE session_id=?',
                (generation + 1, new_count, active_count, session_id),
            )
        _bump_storage_layout_v2(db)
        return _make_reference(session_id, incarnation, new_count, active_count)

    # Fresh incarnation import.
    incarnation = _next_incarnation(db, session_id)
    db.execute('DELETE FROM session_worker_rows WHERE session_id=?', (session_id,))
    if encoded_rows:
        db.executemany(
            'INSERT INTO session_worker_rows('
            'session_id, seq, worker_id, row_hash, byte_len, value) '
            'VALUES (?, ?, ?, ?, ?, ?)',
            [(session_id, seq, wid, row_hash, byte_len, text) for seq, wid, row_hash, byte_len, text in encoded_rows],
        )
    db.execute(
        'INSERT OR REPLACE INTO session_worker_meta('
        'session_id, incarnation, generation, row_count, active_count) '
        'VALUES (?, ?, 1, ?, ?)',
        (session_id, incarnation, len(encoded_rows), active_count),
    )
    _bump_storage_layout_v2(db)
    return _make_reference(session_id, incarnation, len(encoded_rows), active_count)


def load_workers(db, reference, *, owner=None, expected_generation: int | None = None) -> list:
    sid, header = _verify_header(db, reference, owner=owner, expected_generation=expected_generation)
    incarnation, generation, expected_count = header[0], header[1], header[2]
    rows = db.execute(
        'SELECT seq, value FROM session_worker_rows WHERE session_id=? ORDER BY seq',
        (sid,),
    ).fetchall()
    # Re-verify header after reading rows so an interleaved commit on another
    # connection cannot mix generations, and confirm exact row continuity.
    after = db.execute(
        'SELECT incarnation, generation, row_count FROM session_worker_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if after is None or after[0] != incarnation or after[1] != generation:
        raise ValueError('Saved worker records changed during selection.')
    if len(rows) != expected_count or any(seq != idx for idx, (seq, _) in enumerate(rows)):
        raise ValueError('Saved worker records are incomplete or out of sequence.')
    return [json.loads(text) for _, text in rows]


def summary_workers(db, reference, *, owner=None, limit: int = 32) -> list:
    """Bounded worker summary rows for status emitters without loading full histories."""
    sid, header = _verify_header(db, reference, owner=owner)
    incarnation, generation = header[0], header[1]
    rows = db.execute(
        'SELECT value FROM session_worker_rows WHERE session_id=? ORDER BY seq LIMIT ?',
        (sid, limit),
    ).fetchall()
    after = db.execute(
        'SELECT incarnation, generation FROM session_worker_meta WHERE session_id=?',
        (sid,),
    ).fetchone()
    if after is None or after[0] != incarnation or after[1] != generation:
        raise ValueError('Saved worker records changed during selection.')
    return [json.loads(text) for (text,) in rows]


def matches_workers(db, reference, workers: list, *, owner=None) -> bool:
    try:
        return load_workers(db, reference, owner=owner) == workers
    except ValueError:
        return False
