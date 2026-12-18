"""SQLite owns derived search data; callers own source access and authorization."""
import copy
import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


_SIGNATURE_PREFIX = 'v2:'


def _encode_signature(signature):
    if signature is None:
        return None
    return signature if signature.startswith(_SIGNATURE_PREFIX) else _SIGNATURE_PREFIX + signature


def _decode_signature(signature):
    if isinstance(signature, str) and signature.startswith(_SIGNATURE_PREFIX):
        return signature[len(_SIGNATURE_PREFIX):]
    return signature


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


class RecallStore:
    def __init__(self, path):
        path = Path(path)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        path.chmod(0o600)
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA cache_size=-32000')
        self.db.execute('PRAGMA temp_store=MEMORY')
        self.db.execute('PRAGMA secure_delete=ON')
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS sources(id TEXT PRIMARY KEY, signature TEXT, revision TEXT, value TEXT);
          CREATE TABLE IF NOT EXISTS message_rows(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            identity TEXT NOT NULL,
            text TEXT NOT NULL,
            metadata TEXT NOT NULL
          );
          CREATE INDEX IF NOT EXISTS message_rows_session_identity ON message_rows(session_id, identity);
          CREATE TABLE IF NOT EXISTS memories(id TEXT PRIMARY KEY, scope TEXT, target TEXT, revision INTEGER, value TEXT);
          CREATE TABLE IF NOT EXISTS memory_versions(id TEXT, revision INTEGER, value TEXT, PRIMARY KEY(id,revision));
          CREATE TABLE IF NOT EXISTS memory_receipts(id TEXT PRIMARY KEY, fingerprint TEXT, result TEXT);
        ''')
        self._ensure_fts_schema()

    def _ensure_fts_schema(self):
        # Fast-path read without acquiring a SQLite write lock on ordinary opens.
        fts_row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='message_fts'"
        ).fetchone()
        legacy_row = self.db.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone()
        if fts_row is not None and legacy_row is None:
            return
        # Use explicit BEGIN IMMEDIATE + individual execute() statements (never
        # executescript, which implicitly commits) so legacy migration or
        # mixed-version reconciliation is atomic.
        self.db.execute('BEGIN IMMEDIATE')
        try:
            fts_row = self.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='message_fts'"
            ).fetchone()
            legacy_row = self.db.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
            ).fetchone()
            if fts_row is None:
                if legacy_row is not None and "content='message_rows'" not in (legacy_row[0] or ''):
                    self.db.execute('DELETE FROM message_rows')
                    self.db.execute(
                        'INSERT INTO message_rows(session_id, identity, text, metadata) '
                        'SELECT session_id, identity, text, metadata FROM messages'
                    )
                if legacy_row is not None:
                    self.db.execute('DROP TABLE messages')
                    legacy_row = None
                self.db.execute('DROP TRIGGER IF EXISTS message_rows_ai')
                self.db.execute('DROP TRIGGER IF EXISTS message_rows_ad')
                self.db.execute('DROP TRIGGER IF EXISTS message_rows_au')
                self.db.execute(
                    "CREATE VIRTUAL TABLE message_fts USING fts5("
                    "text, session_id UNINDEXED, identity UNINDEXED, metadata UNINDEXED, "
                    "content='message_rows', content_rowid='id', tokenize='unicode61')"
                )
                self.db.execute(
                    'CREATE TRIGGER message_rows_ai AFTER INSERT ON message_rows BEGIN '
                    'INSERT INTO message_fts(rowid, text, session_id, identity, metadata) '
                    'VALUES (new.id, new.text, new.session_id, new.identity, new.metadata); END'
                )
                self.db.execute(
                    'CREATE TRIGGER message_rows_ad AFTER DELETE ON message_rows BEGIN '
                    "INSERT INTO message_fts(message_fts, rowid, text, session_id, identity, metadata) "
                    "VALUES ('delete', old.id, old.text, old.session_id, old.identity, old.metadata); END"
                )
                self.db.execute(
                    'CREATE TRIGGER message_rows_au AFTER UPDATE ON message_rows BEGIN '
                    "INSERT INTO message_fts(message_fts, rowid, text, session_id, identity, metadata) "
                    "VALUES ('delete', old.id, old.text, old.session_id, old.identity, old.metadata); "
                    'INSERT INTO message_fts(rowid, text, session_id, identity, metadata) '
                    'VALUES (new.id, new.text, new.session_id, new.identity, new.metadata); END'
                )
                if self.db.execute('SELECT 1 FROM message_rows LIMIT 1').fetchone() is not None:
                    self.db.execute("INSERT INTO message_fts(message_fts) VALUES('rebuild')")
                # Mark migrated source signatures with v2: prefix so a rolled-back
                # legacy binary sees a signature mismatch and re-indexes instead of
                # returning silent empty search results.
                for sid, sig in self.db.execute('SELECT id, signature FROM sources').fetchall():
                    if isinstance(sig, str) and not sig.startswith(_SIGNATURE_PREFIX):
                        self.db.execute(
                            'UPDATE sources SET signature=? WHERE id=?',
                            (_encode_signature(sig), sid),
                        )
            elif legacy_row is not None:
                # A downgraded older binary recreated legacy `messages` and wrote to it.
                # Only sources whose current raw signature lacks the v2: prefix are
                # owned by the legacy writer; never let stale rows in legacy `messages`
                # overwrite a source that a newer writer has already updated with v2:.
                if "content='message_rows'" not in (legacy_row[0] or ''):
                    legacy_sources = [
                        (sid, sig)
                        for sid, sig in self.db.execute('SELECT id, signature FROM sources').fetchall()
                        if not (isinstance(sig, str) and sig.startswith(_SIGNATURE_PREFIX))
                    ]
                    for sid, sig in legacy_sources:
                        self.db.execute('DELETE FROM message_rows WHERE session_id=?', (sid,))
                        self.db.execute(
                            'INSERT INTO message_rows(session_id, identity, text, metadata) '
                            'SELECT session_id, identity, text, metadata FROM messages WHERE session_id=?',
                            (sid,),
                        )
                        if isinstance(sig, str):
                            self.db.execute(
                                'UPDATE sources SET signature=? WHERE id=?',
                                (_encode_signature(sig), sid),
                            )
                    # Drop message_rows for any sessions deleted by the legacy writer from `sources`.
                    self.db.execute(
                        'DELETE FROM message_rows WHERE session_id NOT IN (SELECT id FROM sources)'
                    )
                self.db.execute('DROP TABLE messages')
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def close(self):
        with self.lock:
            self.db.close()

    @contextmanager
    def atomic(self):
        """Nestable memory transaction, including correction/supersession batches."""
        with self.lock:
            name = 'memory_' + uuid.uuid4().hex
            self.db.execute('SAVEPOINT '+name)
            try:
                yield
                self.db.execute('RELEASE SAVEPOINT '+name)
            except BaseException:
                self.db.execute('ROLLBACK TO SAVEPOINT '+name)
                self.db.execute('RELEASE SAVEPOINT '+name)
                raise

    def _consistent_read(self, reader):
        """Run `reader()` inside one SQLite read snapshot guaranteed free of legacy `messages`."""
        with self.lock:
            for _ in range(3):
                self._ensure_fts_schema()
                in_outer = self.db.in_transaction
                if not in_outer:
                    self.db.execute('BEGIN')
                try:
                    # First SELECT pins the WAL snapshot on `main`; if legacy `messages`
                    # is absent in this snapshot, no concurrent legacy commit can become
                    # visible to `reader()` within the same transaction.
                    legacy = self.db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
                    ).fetchone()
                    if legacy is None:
                        result = reader()
                        if not in_outer:
                            self.db.commit()
                        return result
                except BaseException:
                    if not in_outer and self.db.in_transaction:
                        self.db.rollback()
                    raise
                if not in_outer and self.db.in_transaction:
                    self.db.rollback()
            # Under continuous legacy contention, reconcile and read inside one
            # writer-exclusive snapshot so no interleaved legacy commit can slip in.
            self._ensure_fts_schema()
            in_outer = self.db.in_transaction
            if not in_outer:
                self.db.execute('BEGIN IMMEDIATE')
            try:
                if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'").fetchone() is not None:
                    if not in_outer and self.db.in_transaction:
                        self.db.rollback()
                    self._ensure_fts_schema()
                    if not in_outer:
                        self.db.execute('BEGIN IMMEDIATE')
                result = reader()
                if not in_outer:
                    self.db.commit()
                return result
            except BaseException:
                if not in_outer and self.db.in_transaction:
                    self.db.rollback()
                raise

    def signatures(self):
        return self._consistent_read(
            lambda: {sid: _decode_signature(sig) for sid, sig in self.db.execute('SELECT id,signature FROM sources')}
        )

    def source_count(self):
        with self.lock:
            return int(self.db.execute('SELECT COUNT(*) FROM sources').fetchone()[0])

    def signature(self, sid):
        def _read():
            row = self.db.execute('SELECT signature FROM sources WHERE id=?', (sid,)).fetchone()
            return _decode_signature(row[0]) if row is not None else None
        return self._consistent_read(_read)

    def replace(self, session, signature, revision, rows):
        sid = session['id']
        with self.lock, self.db:
            self.db.execute('DELETE FROM message_rows WHERE session_id=?', (sid,))
            self.db.execute('INSERT OR REPLACE INTO sources VALUES (?,?,?,?)',
                (sid, _encode_signature(signature), json.dumps(revision), json.dumps(session)))
            values = []
            for index, row in enumerate(rows):
                if row.get('role') not in {'user', 'assistant', 'task', 'artifact'} or not isinstance(row.get('text'), str):
                    continue
                identity = row.get('id') or digest([sid, index, row.get('role'), row['text']])
                metadata = {'index': index, 'messageId': identity, 'role': row['role'], 'via': row.get('via'),
                    'sha256': hashlib.sha256(row['text'].encode()).hexdigest(),
                    'sourceKind':row.get('sourceKind','message'), 'recordId':row.get('recordId'), 'recordRevision':row.get('recordRevision')}
                values.append((sid, identity, row['text'], json.dumps(metadata)))
            self.db.executemany('INSERT INTO message_rows(session_id, identity, text, metadata) VALUES (?,?,?,?)', values)
        return len(values)

    def delete_sources(self, session_ids):
        ids = [sid for sid in session_ids if sid]
        if not ids:
            return
        with self.lock, self.db:
            for sid in ids:
                self.db.execute('DELETE FROM message_rows WHERE session_id=?', (sid,))
                self.db.execute('DELETE FROM sources WHERE id=?', (sid,))

    def prune(self, retained):
        with self.lock, self.db:
            for sid, in self.db.execute('SELECT id FROM sources').fetchall():
                if sid not in retained:
                    self.db.execute('DELETE FROM message_rows WHERE session_id=?', (sid,))
                    self.db.execute('DELETE FROM sources WHERE id=?', (sid,))

    def search(self, query, allowed, offset=0, limit=20):
        # User text is data, not an FTS expression. Limit term count and quote it.
        terms = re.findall(r'\w+', query, flags=re.UNICODE)[:20]
        if not terms:
            return {'items': [], 'nextOffset': None}
        match = ' AND '.join('"'+term.replace('"', '""')+'"' for term in terms)
        def _run_search():
            self.db.execute('CREATE TEMP TABLE IF NOT EXISTS allowed_sources(id TEXT PRIMARY KEY)')
            self.db.execute('DELETE FROM allowed_sources')
            self.db.executemany('INSERT INTO allowed_sources VALUES (?)', ((sid,) for sid in allowed))
            return self.db.execute('''SELECT message_fts.session_id,message_fts.identity,message_fts.metadata,
              snippet(message_fts,0,'','',' … ',48),sources.value,sources.revision,bm25(message_fts)
              FROM message_fts JOIN allowed_sources ON allowed_sources.id=message_fts.session_id
              JOIN sources ON sources.id=message_fts.session_id WHERE message_fts MATCH ?
              ORDER BY bm25(message_fts),message_fts.session_id,message_fts.identity LIMIT ? OFFSET ?''',
                (match, limit+1, offset)).fetchall()
        values = self._consistent_read(_run_search)
        items = [{'sessionId': sid, 'messageId': identity, **json.loads(metadata), 'snippet': snippet[:1000],
            'session': json.loads(session), 'sourceRevision': json.loads(revision), 'rank': score,
            'reference': {'sessionId': sid, 'messageId': identity, 'sourceRevision': json.loads(revision)}}
            for sid, identity, metadata, snippet, session, revision, score in values[:limit]]
        return {'items': items, 'nextOffset': offset+limit if len(values)>limit else None}

    def message(self, sid, identity, offset=0, limit=4000):
        row = self._consistent_read(
            lambda: self.db.execute('''SELECT message_rows.text,message_rows.metadata,sources.revision
                FROM message_rows JOIN sources ON sources.id=message_rows.session_id
                WHERE message_rows.session_id=? AND message_rows.identity=?''', (sid, identity)).fetchone()
        )
        if row is None:
            raise ValueError('This indexed source is unavailable; refresh the index and search again.')
        text, metadata, revision = row
        return {**json.loads(metadata), 'sessionId': sid, 'sourceRevision': json.loads(revision),
            'text': text[offset:offset+limit], 'offset': offset,
            'nextOffset': offset+limit if offset+limit<len(text) else None}

    def list_memories(self, scopes, offset=0, limit=20):
        with self.lock:
            # Scope count is bounded by host policy (task, workspace, global).
            where = '1' if scopes is None else ' OR '.join('(scope=? AND target=?)' for _ in scopes) or '0'
            rows = self.db.execute('SELECT value FROM memories WHERE '+where+' ORDER BY id LIMIT ? OFFSET ?',
                (*[v for pair in (scopes or []) for v in pair], limit+1, offset)).fetchall()
        return {'items': [json.loads(row[0]) for row in rows[:limit]],
            'nextOffset': offset+limit if len(rows)>limit else None}

    def memory(self, identity):
        with self.lock:
            row = self.db.execute('SELECT value FROM memories WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise ValueError('This memory was deleted or is unavailable.')
        return json.loads(row[0])

    def versions(self, identity):
        self.memory(identity)
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                'SELECT value FROM memory_versions WHERE id=? ORDER BY revision DESC LIMIT 50', (identity,))]

    def receipt(self, command_id, fingerprint):
        with self.lock:
            row = self.db.execute('SELECT fingerprint,result FROM memory_receipts WHERE id=?', (command_id,)).fetchone()
        if row is None:
            return None
        if row[0] != fingerprint:
            raise ValueError('This command ID was already used with different contents.')
        return {**json.loads(row[1]), 'duplicate': True}

    def mutate(self, action, args, *, command_id, provenance, request_fingerprint=None, receipt_provenance=False):
        fingerprint = request_fingerprint or digest([action,args,provenance])
        with self.atomic():
            old = self.db.execute('SELECT fingerprint,result FROM memory_receipts WHERE id=?', (command_id,)).fetchone()
            if old:
                if old[0] != fingerprint:
                    raise ValueError('This command ID was already used with different contents.')
                return {**json.loads(old[1]), 'duplicate': True}
            if action == 'memory.create':
                if self.db.execute('SELECT COUNT(*) FROM memories').fetchone()[0]>=10000:
                    raise ValueError('Inspect and delete unused memories before adding more.')
                record = {'id': uuid.uuid4().hex, 'revision': 0, 'scope': args['scope'], 'target': args['target'],
                    'createdAt': time.time(), 'provenance': copy.deepcopy(provenance)}
            else:
                record = self.memory(args['id'])
                if record['revision'] != args['expectedRevision']:
                    raise ValueError('This memory changed. Read its current revision before editing.')
                if record.get('automationSourceKey'):
                    self.db.execute('INSERT OR IGNORE INTO memory_suppression VALUES (?)', (record['automationSourceKey'],))
            if action == 'memory.delete':
                self.db.execute('DELETE FROM memories WHERE id=?', (record['id'],))
                self.db.execute('DELETE FROM memory_versions WHERE id=?', (record['id'],))
                result = {'id': record['id'], 'deleted': True, 'revision': record['revision']+1}
            else:
                text = args['text'].strip()
                if not text or len(text)>8000:
                    raise ValueError('Memory text must contain 1–8000 characters.')
                record.update(text=text, updatedAt=time.time(), revision=record['revision']+1,
                    provenance=copy.deepcopy(provenance), source=copy.deepcopy(args.get('source', record.get('source'))))
                for key in ('automationKey', 'automationSourceKey', 'supersedes', 'supersededBy'):
                    if key in args:
                        record[key] = copy.deepcopy(args[key])
                self.db.execute('INSERT OR REPLACE INTO memories VALUES (?,?,?,?,?)',
                    (record['id'],record['scope'],record['target'],record['revision'],json.dumps(record)))
                self.db.execute('INSERT INTO memory_versions VALUES (?,?,?)',
                    (record['id'],record['revision'],json.dumps(record)))
                # Bounded history, explicitly reported by the host.
                self.db.execute('DELETE FROM memory_versions WHERE id=? AND revision<=?', (record['id'],record['revision']-50))
                result = {'id': record['id'], 'revision': record['revision'], 'scope': record['scope'], 'target': record['target']}
            # Receipts never retain the deleted note text or prior versions.
            if receipt_provenance:
                result['provenance'] = copy.deepcopy(provenance)
            self.db.execute('INSERT INTO memory_receipts VALUES (?,?,?)', (command_id,fingerprint,json.dumps(result)))
            return result
