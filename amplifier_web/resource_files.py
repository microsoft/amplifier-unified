"""Immutable, content-addressed artifact files and selected inline index pages."""
import asyncio
from collections import OrderedDict
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
import hashlib
from itertools import islice
import json
import os
import re
import sqlite3
import stat
import threading
import time
from pathlib import Path

EXECUTION_ROOT_FORMAT = 'unified-execution-records/1'
_EXECUTION_ROOT_INDEX = 'execution-root/1:'


def root(db):
    path = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    return Path(path).parent / 'artifacts' if path else None


@dataclass(frozen=True)
class Prepared:
    encoded: bytes
    identity: str
    size: int
    execution_root: bool = False

    @property
    def text(self):
        # Only inline SQLite resources need text. Keep the normal file path in
        # its final UTF-8 form through hashing and atomic publication.
        return self.encoded.decode('utf-8')


def prepare(value):
    """Pure canonical preparation, safe to run without a database in a worker."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    encoded = text.encode()
    format_name = value.get('format') if type(value) is dict else None
    return Prepared(encoded, hashlib.sha256(encoded).hexdigest(), len(encoded),
                    type(format_name) is str and format_name == EXECUTION_ROOT_FORMAT)


def write_prepared(directory, prepared):
    """Existing file protocol; caller must retain SQLite writer exclusion.

    Returns True when this call freshly wrote the artifact bytes to disk,
    False when an existing same-size file was adopted or no directory exists.
    """
    if directory is None:
        return False
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / (prepared.identity + '.json')
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size != prepared.size:
            raise ValueError('Existing artifact file conflicts with its content identity; file preserved.')
        return False
    from .host.storage import SessionStore
    SessionStore._atomic(path, prepared.encoded)
    return True


def _stage(db, prepared):
    directory = root(db)
    pointer = (_EXECUTION_ROOT_INDEX if prepared.execution_root else '') + prepared.identity
    indexed = prepared.text if directory is None else json.dumps({'$blob': pointer})
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute('BEGIN IMMEDIATE')
    db.execute('SAVEPOINT resource_put')
    return directory, indexed, owns_transaction


def _rollback_put(db, owns_transaction):
    db.execute('ROLLBACK TO resource_put')
    db.execute('RELEASE resource_put')
    if owns_transaction:
        db.rollback()


def _index_prepared(db, prepared, indexed):
    db.execute('INSERT OR IGNORE INTO state_resources VALUES (?, ?)', (prepared.identity, indexed))
    if prepared.execution_root and root(db) is not None:
        existing = db.execute('SELECT value FROM state_resources WHERE id=?', (prepared.identity,)).fetchone()[0]
        if json.loads(existing) != {'$blob': _EXECUTION_ROOT_INDEX + prepared.identity}:
            raise ValueError('Execution root index conflicts with its required format; original preserved.')


def put(db, value):
    prepared = prepare(value)
    return put_prepared(db, prepared)


def put_prepared(db, prepared, *, _execution_index=False, fresh_out=None):
    """Adopt prepared bytes through the same transaction and file checks."""
    directory, indexed, owns_transaction = _stage(db, prepared)
    freshly_written = False
    try:
        if _execution_index and directory is not None and not prepared.execution_root:
            # An outer deferred transaction may not hold the writer yet. Take
            # the same exclusion before inspecting representation or paths.
            db.execute('UPDATE state_resources SET value=value WHERE 0')
            existing = db.execute('SELECT value FROM state_resources WHERE id=?',
                                  (prepared.identity,)).fetchone()
            eligible = (prepared.size <= 8192 if existing is None
                        else existing[0] == prepared.text)
            path = directory / (prepared.identity + '.json')
            if eligible and not path.exists() and not path.is_symlink():
                # Do not convert file pointers or hide conflicting orphan files.
                directory, indexed = None, prepared.text
        existed_before = db.execute(
            'SELECT 1 FROM state_resources WHERE id=?', (prepared.identity,)
        ).fetchone() is not None
        _index_prepared(db, prepared, indexed)
        freshly_written = bool(write_prepared(directory, prepared)) and not existed_before
        db.execute('RELEASE resource_put')
    except BaseException:
        _rollback_put(db, owns_transaction)
        raise
    if fresh_out is not None:
        fresh_out['fresh'] = freshly_written
    return {'$resource': prepared.identity, 'bytes': prepared.size}


def put_execution_index(db, value):
    """Inline new execution-index payloads up to 8 KiB; retain exact inline rows.

    Existing backing paths and non-inline index rows keep normal file adoption.
    Tagged execution roots always retain their existing file-backed protocol.
    """
    return put_prepared(db, prepare(value), _execution_index=True)


def put_execution_root(db, value):
    """Keep canonical bytes; older file-backed readers must refuse this root.

    Older resource decoders reject a $blob pointer unequal to its resource ID,
    including during reachability collection. An unfamiliar ordinary wrapper
    would instead look like an empty leaf and could lose retained descendants.
    In-memory resources cannot outlive their process and remain inline.
    """
    if value.get('format') != EXECUTION_ROOT_FORMAT:
        raise ValueError('Unsupported execution root format.')
    return put(db, value)


async def settle_worker(function, *args):
    """Cancellation cannot release an owned write while its worker still runs."""
    task = asyncio.create_task(asyncio.to_thread(function, *args))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break
    if cancelled:
        # Retrieve any worker failure, but preserve the caller's cancellation.
        try:
            task.result()
        except BaseException:
            pass
        raise asyncio.CancelledError()
    return task.result()


async def put_prepared_async(db, prepared):
    """Owner-thread DB, detached file worker; caller holds its app lock.

    Like put(), successful return leaves commit to the caller. No DB or cursor
    crosses into the worker. Keep the caller lock until commit/rollback so GC on
    the same connection cannot enter; other connections use BEGIN IMMEDIATE.
    """
    directory, indexed, owns_transaction = _stage(db, prepared)
    try:
        _index_prepared(db, prepared, indexed)
        await settle_worker(write_prepared, directory, prepared)
        db.execute('RELEASE resource_put')
    except BaseException:
        _rollback_put(db, owns_transaction)
        raise
    return {'$resource': prepared.identity, 'bytes': prepared.size}


async def put_async(db, value):
    prepared = await settle_worker(prepare, value)
    return await put_prepared_async(db, prepared)


@dataclass(frozen=True)
class Detached:
    directory: Path | None
    identity: str
    indexed: str


_HEX64 = re.compile(r'[a-f0-9]{64}')
_DETACH_BATCH = 500


def detach(db, identity):
    """Capture an indexed read on the database owner thread, without file I/O."""
    if not isinstance(identity, str) or not _HEX64.fullmatch(identity):
        raise ValueError('Invalid state resource.')
    row = db.execute('SELECT value FROM state_resources WHERE id=?', (identity,)).fetchone()
    if row is None:
        raise ValueError('State resource is unavailable.')
    return Detached(root(db), identity, row[0])


def detach_many(db, identities):
    """Batched equivalent of {i: detach(db, i) for i in identities}.

    Resolves root(db) once and fetches state_resources in bounded IN(...) chunks
    so background storage GC does not execute thousands of PRAGMA database_list
    and single-row SELECT calls while holding app.lock / BEGIN IMMEDIATE.
    """
    unique = []
    seen = set()
    for identity in identities:
        if not isinstance(identity, str) or not _HEX64.fullmatch(identity):
            raise ValueError('Invalid state resource.')
        if identity not in seen:
            seen.add(identity)
            unique.append(identity)
    if not unique:
        return {}
    directory = root(db)
    found = {}
    for start in range(0, len(unique), _DETACH_BATCH):
        chunk = unique[start:start + _DETACH_BATCH]
        placeholders = ','.join('?' * len(chunk))
        for key, value in db.execute(
            f'SELECT id, value FROM state_resources WHERE id IN ({placeholders})',
            chunk,
        ):
            found[key] = value
    if len(found) != len(unique):
        raise ValueError('State resource is unavailable.')
    return {identity: Detached(directory, identity, found[identity]) for identity in unique}


def read_detached(source, *, max_bytes=None):
    """File, JSON and identity work without a live connection or cursor."""
    text = source.indexed
    if max_bytes is not None and len(text.encode()) > max_bytes:
        raise ValueError('Oversized artifact index.')
    value = json.loads(text)
    execution_root = False
    if isinstance(value, dict) and set(value) == {'$blob'}:
        execution_root = value['$blob'] == _EXECUTION_ROOT_INDEX + source.identity
        if (value['$blob'] != source.identity and not execution_root) or source.directory is None:
            raise ValueError('Invalid artifact index')
        path = source.directory / (source.identity + '.json')
        with _open_blob(path) as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or (max_bytes is not None and before.st_size > max_bytes):
                raise ValueError('Invalid or oversized artifact file.')
            encoded = stream.read(before.st_size + 1 if max_bytes is None else max_bytes + 1)
            after = os.fstat(stream.fileno())
            fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
            if len(encoded) != before.st_size or any(getattr(before, key) != getattr(after, key) for key in fields):
                raise ValueError('Artifact changed while reading.')
        if hashlib.sha256(encoded).hexdigest() != source.identity:
            raise ValueError('Artifact content conflicts with its identity.')
        value = json.loads(encoded)
    elif hashlib.sha256(text.encode()).hexdigest() != source.identity:
        raise ValueError('Artifact content conflicts with its identity.')
    if execution_root and (not isinstance(value, dict) or value.get('format') != EXECUTION_ROOT_FORMAT):
        raise ValueError('Unsupported execution root format.')
    return value


_EVIDENCE = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')


def _open_blob(path):
    if os.name == 'nt':
        from .windows_read_files import open_file
        return open_file(path)
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb')


def _stream_signature(stream):
    if os.name == 'nt':
        from .windows_read_files import stream_signature
        return stream_signature(stream)
    info = os.fstat(stream.fileno())
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Artifact backing file is not regular.')
    return tuple(getattr(info, key) for key in _EVIDENCE)


def _blob_index(source):
    # A file pointer is tiny. Never decode an inline resource just to decide
    # whether it is a pointer (inline display bodies can be arbitrarily large).
    if (not isinstance(source.indexed, str) or not isinstance(source.identity, str)
            or not re.fullmatch('[a-f0-9]{64}', source.identity)):
        raise ValueError('Invalid artifact index.')
    if len(source.indexed) <= 128:
        def unique(pairs):
            value = {}
            for name, item in pairs:
                if name in value:
                    raise ValueError('Invalid artifact index.')
                value[name] = item
            return value
        value = json.loads(source.indexed, object_pairs_hook=unique)
        if isinstance(value, dict) and '$blob' in value:
            if (value not in ({'$blob': source.identity}, {'$blob': _EXECUTION_ROOT_INDEX + source.identity})
                    or source.directory is None):
                raise ValueError('Invalid artifact index.')
            return True
    return False


def detached_signature(source):
    """Worker-only evidence for a previously validated exact Detached read."""
    if not _blob_index(source):
        return ('inline', source.identity)
    if os.name == 'nt':
        with _open_blob(source.directory / (source.identity + '.json')) as stream:
            return _stream_signature(stream)
    info = (source.directory / (source.identity + '.json')).lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Artifact backing file is not regular.')
    return tuple(getattr(info, key) for key in _EVIDENCE)


class _InlineStream:
    """Seekable bytes over an existing inline index without a full UTF-8 copy."""
    def __init__(self, text):
        self.text = text
        self.character = self.position = 0
        self.pending = b''

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.pending = b''

    def tell(self):
        return self.position

    def read(self, size):
        if not 0 <= size <= 64 * 1024:
            raise ValueError('Projection reads must be bounded.')
        chunks, remaining = [], size
        while remaining:
            if not self.pending:
                if self.character == len(self.text):
                    break
                end = min(len(self.text), self.character + 8192)
                self.pending = self.text[self.character:end].encode()
                self.character = end
            count = min(remaining, len(self.pending))
            chunks.append(self.pending[:count])
            self.pending = self.pending[count:]
            remaining -= count
            self.position += count
        return b''.join(chunks)

    def seek(self, offset):
        if type(offset) is not int or offset < 0:
            raise ValueError('Invalid projection offset.')
        if offset < self.position:
            self.character = self.position = 0
            self.pending = b''
        while self.position < offset:
            if not self.read(min(64 * 1024, offset - self.position)):
                raise ValueError('Projection offset exceeds the resource.')
        return self.position


def project_detached(source, projector, *, max_bytes=None):
    """Generic bounded bytes projection; no JSON/body policy or live SQLite.

    The callback receives a seekable binary stream and must bound its own
    projection memory. Its result cannot escape until the COMPLETE resource
    hash, regular/no-follow file and before/after descriptor AND path evidence
    agree. Seeking by the callback does not omit bytes from hash validation.
    File validation reads at most the admitted size plus one growth sentinel.
    max_bytes also bounds inline validation; the callback still bounds its reads.
    """
    blob = _blob_index(source)
    path = source.directory / (source.identity + '.json') if blob else None
    signature = detached_signature(source)
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError('Invalid projection byte budget.')
    limit = signature[2] if blob else max_bytes
    if blob and max_bytes is not None and limit > max_bytes:
        raise ValueError('Artifact exceeds the projection byte budget.')
    stream = _open_blob(path) if blob else _InlineStream(source.indexed)
    with stream as stream:
        if blob:
            if signature != _stream_signature(stream):
                raise ValueError('Artifact changed before projection.')
        projection = projector(stream)
        stream.seek(0)
        digest, size = hashlib.sha256(), 0
        while chunk := stream.read(64 * 1024 if limit is None else min(64 * 1024, limit - size + 1)):
            if limit is not None and size + len(chunk) > limit:
                raise ValueError('Artifact grew or exceeds the projection byte budget.')
            digest.update(chunk)
            size += len(chunk)
        if digest.hexdigest() != source.identity:
            raise ValueError('Artifact content conflicts with its identity.')
        if blob:
            if (size != signature[2] or signature != _stream_signature(stream)
                    or detached_signature(source) != signature):
                raise ValueError('Artifact changed during projection.')
    return projection, signature


@dataclass(frozen=True)
class ValidatedReference:
    source: Detached
    signature: tuple
    size: int


def validate_reference(db, reference, *, freshly_written=False):
    """Compact evidence for an adopted file; the caller still owns commit.

    Existing-file adoption checks size, not content. Validate the COMPLETE hash
    before retaining evidence when adopting a pre-existing file. When this
    writer just atomically wrote the already-hashed bytes under writer
    exclusion, capturing its file witness avoids re-reading and re-hashing
    tens of megabytes off disk.
    """
    if not db.in_transaction:
        raise ValueError('Resource validation requires writer exclusion.')
    source = detach(db, reference['$resource'])
    if not _blob_index(source):
        return None
    if freshly_written:
        signature = detached_signature(source)
    else:
        _, signature = project_detached(source, lambda stream: None)
    if signature[2] != reference['bytes']:
        raise ValueError('Artifact size conflicts with its reference.')
    return ValidatedReference(source, signature, reference['bytes'])


def reuse_reference(db, evidence):
    """Recheck committed evidence under the ordinary resource writer boundary.

    A missing index/file can be prepared and adopted again. Changed file
    evidence requires full validation on that path; a conflicting index or
    non-regular file must never become a successful cached save.
    """
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute('BEGIN IMMEDIATE')
    try:
        if not owns_transaction:
            # A caller may have opened a deferred/read-only transaction. As
            # ordinary adoption's INSERT does, acquire writer exclusion before
            # trusting the index/file pair, without changing any resource row.
            db.execute('UPDATE state_resources SET value=value WHERE 0')
        indexed = db.execute('SELECT value FROM state_resources WHERE id=?',
                             (evidence.source.identity,)).fetchone()
        if indexed is None:
            return None
        source = Detached(root(db), evidence.source.identity, indexed[0])
        if source != evidence.source:
            raise ValueError('Saved artifact index changed; original file preserved.')
        try:
            signature = detached_signature(source)
        except FileNotFoundError:
            return None
        if signature != evidence.signature:
            return None
        if signature[2] != evidence.size:
            raise ValueError('Artifact size conflicts with its reference.')
        return {'$resource': source.identity, 'bytes': evidence.size}
    except BaseException:
        if owns_transaction:
            db.rollback()
        raise


def resolve(db, identity, value):
    if isinstance(value, dict) and set(value) == {'$blob'}:
        if value['$blob'] == _EXECUTION_ROOT_INDEX + identity:
            return read_detached(Detached(root(db), identity, json.dumps(value)))
        if value['$blob'] != identity:
            raise ValueError('Invalid artifact index')
        if os.name == 'nt':
            return read_detached(Detached(root(db), identity, json.dumps(value)))
        return json.loads((root(db) / (identity + '.json')).read_text())
    return value


class ReferenceBudgetExceeded(ValueError):
    def __init__(self, reason):
        super().__init__('Background resource roots exceeded the ' + reason + ' budget.')
        self.reason = reason


class ReferenceBudget:
    """Cooperative background admission, never a partial reachability proof.

    Check fields as well as containers so one wide list cannot escape the work
    limit. JSON is indivisible; refuse oversized records before decoding and
    check time again afterwards. Explicit/offline collection has no such budget.
    """
    def __init__(self, *, seconds=0.020, fields=50_000, json_chars=262_144, clock=None):
        self.clock = clock or time.monotonic
        self.deadline = self.clock() + seconds
        self.max_fields, self.max_json_chars = fields, json_chars
        self.fields = 0

    def check(self):
        if self.clock() >= self.deadline:
            raise ReferenceBudgetExceeded('deadline')

    def step(self):
        self.fields += 1
        if self.fields > self.max_fields:
            raise ReferenceBudgetExceeded('fields')
        if self.fields % 64 == 0:
            self.check()

    def decode(self, text):
        self.check()
        if len(text) > self.max_json_chars:
            raise ReferenceBudgetExceeded('json-size')
        value = json.loads(text)
        self.check()
        return value


def references(value, *, budget=None):
    """Walk containers, not every scalar, without hydrating cold payloads.

    Shared projections can expose the same mutable graph several times. Retain
    each visited container until this walk ends, within the traversal limit:
    stopping duplicate suppression early can revisit a large shared graph until
    valid roots exceed that limit. This is not a cache across mutable reads.
    """
    from .cold_display import ColdRecord
    pending, seen = [value], {}
    scalars = {str, int, float, bool, type(None)}
    while pending:
        if budget is not None:
            budget.step()
        current = pending.pop()
        identity = id(current)
        if identity in seen:
            continue
        if isinstance(current, dict):
            if type(current) is dict or isinstance(current, ColdRecord):
                reference, children = dict.get(current, '$resource'), dict.values(current)
                owner = getattr(current, '_working_execution', None)
                if owner is not None:
                    # The committed immutable root remains in _coldFields.
                    # Only newly admitted/current values add live reachability.
                    pending.append(owner.current)
            else:
                reference, children = current.get('$resource'), current.values()
        elif isinstance(current, list):
            reference, children = None, current
        elif isinstance(current, Mapping):
            reference, children = current.get('$resource'), current.values()
        else:
            continue
        if len(seen) >= 1_000_000:
            raise ValueError('Resource reference graph exceeds the traversal limit.')
        seen[identity] = current  # Strong reference prevents temporary ID reuse.
        if isinstance(reference, str):
            yield reference
        for child in children:
            if budget is not None:
                budget.step()
            # Most fields are strings/numbers. Avoid a recursive generator and
            # Mapping ABC checks for ordinary JSON scalars on this hot path.
            kind = type(child)
            if kind is dict or kind is list or (
                    kind not in scalars
                    and isinstance(child, (Mapping, list))):
                pending.append(child)


def retained_references(db, state, *, budget=None, phase=None):
    """References from complete state and durable client/operation records."""
    with phase('live') if phase else nullcontext():
        if budget is not None:
            budget.check()
        pending = list(references(state, budget=budget))
        if budget is not None:
            budget.check()
    # A hydrated mutable field can drop its in-memory cold reference before its
    # next save. The last committed global manifest still owns that exact blob.
    with phase('durable') if phase else nullcontext():
        from .state_records import load
        decode = budget.decode if budget is not None else json.loads
        saved = load(db, decode=decode) if db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='state'").fetchone() else None
        if saved:
            pending.extend(references(saved, budget=budget))
        # Persisted client records remain roots even before ClientViews is loaded
        # at startup, and when their browser is disconnected or another is bound.
        for table in ('smart_tool_operations', 'client_views', 'conversation_shares', 'output_records'):
            if budget is not None:
                budget.check()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                for (text,) in db.execute('SELECT value FROM ' + table):
                    pending.extend(references(decode(text), budget=budget))
        if budget is not None:
            budget.check()
    return pending


def restore(db, state, identity, value):
    """Restore an exact missing, directly retained resource without replay."""
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if hashlib.sha256(encoded.encode()).hexdigest() != identity:
        raise ValueError('Recovery content does not match the saved resource identity.')
    if identity not in retained_references(db, state):
        raise ValueError('Recovery requires an existing saved reference to this resource.')
    from .state_storage import resource
    if db.execute('SELECT 1 FROM state_resources WHERE id=?', (identity,)).fetchone():
        try:
            existing = resource(db, identity)
        except FileNotFoundError:
            pass
        else:
            if existing != value:
                raise ValueError('Existing resource content conflicts with recovery content.')
            return {'id': identity, 'restored': False}
    directory = root(db)
    path = directory / (identity + '.json') if directory else None
    if path and path.exists() and path.read_text() != encoded:
        raise ValueError('Existing resource file conflicts with recovery content.')
    put(db, value)
    return {'id': identity, 'restored': True}


def marked_references(db, state):
    """Return retained graph, or None when any reachability is uncertain."""
    states = state if isinstance(state, list) else [state]
    if any(isinstance(row, dict) and row.get('_viewRecoveryPending') for row in states):
        return None  # a failed presentation rollback can retain unknown blob roots
    from .state_storage import resource
    pending = retained_references(db, state)
    marked = set()
    while pending:
        identity = pending.pop()
        if identity in marked:
            continue
        marked.add(identity)
        if not db.execute('SELECT 1 FROM state_resources WHERE id=?', (identity,)).fetchone():
            return None  # Its unavailable body may retain other sources.
        else:
            try:
                pending.extend(references(resource(db, identity)))
            except (OSError, ValueError, TypeError, KeyError):
                # Unknown nested references cannot be proven unreferenced. Keep
                # all sources until the damaged retained artifact is recovered.
                return None
    return marked


def detached_references(source):
    """Validate the actual body and walk all nested edges away from SQLite."""
    return list(references(read_detached(source)))


class ReferenceEdges:
    """Bounded derived edges for validated immutable resources, never body values.

    File-backed entries in ``entries`` are usable only for the exact Detached
    index and unchanged device/inode/size/mtime/ctime. Changed, missing, or
    non-regular files must be revalidated or refuse collection; a cached graph
    is never deletion authority.

    Validated inline rows are cached separately in ``inline_entries`` keyed by
    ``(identity, byte_length, sha256_digest)`` (only when the SHA-256 of the
    inline payload matches ``identity``), so inline payload text is never
    retained in RAM or written to disk. Both ``entries`` and ``inline_entries``
    are independently bounded by ``max_entries`` and ``max_edges``.

    When ``cache_path`` is provided, validated file-backed edges are persisted
    in a separate rebuildable SQLite file so cold server restarts avoid
    re-reading gigabytes of immutable artifacts just to rebuild the reference
    graph.
    """
    _CACHE_SCHEMA_VERSION = 1

    def __init__(self, *, max_entries=65_536, max_edges=262_144, cache_path=None):
        self.entries = OrderedDict()
        self.inline_entries = OrderedDict()
        self.max_entries, self.max_edges = max_entries, max_edges
        self.edge_count = 0
        self.inline_edge_count = 0
        self.hits = self.misses = self.bytes_read = 0
        self._cache_path = Path(cache_path) if cache_path is not None else None
        self._cache_db = None
        self._cache_lock = threading.Lock()
        self._pending_writes = []

    @staticmethod
    def _entry_integrity(identity, indexed, sig_json, edges_json):
        payload = json.dumps(
            ('reference-edges/1', identity, indexed, sig_json, edges_json),
            ensure_ascii=False,
            separators=(',', ':'),
        ).encode('utf-8')
        return hashlib.sha256(payload).hexdigest()

    def _open_cache(self):
        if self._cache_path is None:
            return None
        if self._cache_db is not None:
            return self._cache_db
        db = None
        try:
            if self._cache_path.is_symlink():
                self._cache_path = None
                return None
            self._cache_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            db = sqlite3.connect(self._cache_path, timeout=2.0, check_same_thread=False)
            try:
                self._cache_path.chmod(0o600)
            except OSError:
                pass
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('PRAGMA synchronous=NORMAL')
            db.execute('PRAGMA temp_store=MEMORY')
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version != self._CACHE_SCHEMA_VERSION:
                db.execute('DROP TABLE IF EXISTS reference_edges')
                db.execute(f'PRAGMA user_version={self._CACHE_SCHEMA_VERSION}')
            db.execute(
                'CREATE TABLE IF NOT EXISTS reference_edges ('
                'id TEXT PRIMARY KEY, indexed TEXT NOT NULL, signature TEXT NOT NULL, '
                'edges TEXT NOT NULL, integrity TEXT NOT NULL)'
            )
            db.commit()
            self._cache_db = db
            return db
        except (OSError, sqlite3.Error):
            if db is not None:
                try:
                    db.close()
                except sqlite3.Error:
                    pass
            self._cache_path = None
            return None

    def _read_disk(self, source, signature):
        if self._cache_path is None:
            return None
        with self._cache_lock:
            if self._cache_db is None and not self._cache_path.exists():
                return None
            db = self._open_cache()
            if db is None:
                return None
            try:
                row = db.execute(
                    'SELECT indexed, signature, edges, integrity FROM reference_edges WHERE id=?',
                    (source.identity,),
                ).fetchone()
            except sqlite3.Error:
                return None
        if row is None or any(not isinstance(col, str) for col in row):
            return None
        indexed, sig_json, edges_json, integrity = row
        expected_sig = json.dumps(list(signature), separators=(',', ':'))
        if indexed != source.indexed or sig_json != expected_sig:
            return None
        if integrity != self._entry_integrity(source.identity, indexed, sig_json, edges_json):
            return None
        try:
            parsed = json.loads(edges_json)
        except (ValueError, TypeError):
            return None
        if not isinstance(parsed, list) or any(
            not isinstance(edge, str) or not re.fullmatch('[a-f0-9]{64}', edge) for edge in parsed
        ):
            return None
        return tuple(parsed)

    def _stage_disk(self, source, signature, edges):
        if self._cache_path is None:
            return
        sig_json = json.dumps(list(signature), separators=(',', ':'))
        edges_json = json.dumps(sorted(edges), separators=(',', ':'))
        integrity = self._entry_integrity(source.identity, source.indexed, sig_json, edges_json)
        with self._cache_lock:
            self._pending_writes.append((source.identity, source.indexed, sig_json, edges_json, integrity))
            if len(self._pending_writes) >= 64:
                self._flush_locked()

    def _flush_locked(self):
        if not self._pending_writes:
            return
        db = self._open_cache()
        if db is None:
            self._pending_writes.clear()
            return
        batch = self._pending_writes
        self._pending_writes = []
        try:
            db.executemany(
                'INSERT OR REPLACE INTO reference_edges(id, indexed, signature, edges, integrity) '
                'VALUES (?, ?, ?, ?, ?)',
                batch,
            )
            db.commit()
        except (sqlite3.Error, OverflowError, ValueError, TypeError):
            try:
                db.rollback()
            except sqlite3.Error:
                pass

    def drop_ids(self, identities):
        ids = [identity for identity in identities if isinstance(identity, str)]
        if not ids:
            return
        id_set = set(ids)
        for key in [k for k in self.inline_entries if k[0] in id_set]:
            self._drop_inline(key)
        if self._cache_path is None:
            return
        with self._cache_lock:
            if self._cache_db is None and not self._cache_path.exists():
                return
            db = self._open_cache()
            if db is None:
                return
            try:
                db.executemany('DELETE FROM reference_edges WHERE id=?', ((i,) for i in ids))
                db.commit()
            except sqlite3.Error:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass

    def flush(self):
        with self._cache_lock:
            self._flush_locked()

    def close(self):
        with self._cache_lock:
            self._flush_locked()
            if self._cache_db is not None:
                try:
                    self._cache_db.close()
                except sqlite3.Error:
                    pass
                self._cache_db = None

    def _drop(self, key):
        prior = self.entries.pop(key, None)
        if prior is not None:
            self.edge_count -= len(prior[1])

    def _remember(self, source, signature, edges):
        if self.max_entries > 0 and len(edges) <= self.max_edges:
            while self.entries and (len(self.entries) >= self.max_entries
                                    or self.edge_count + len(edges) > self.max_edges):
                self._drop(next(iter(self.entries)))
            self.entries[source] = (signature, edges)
            self.edge_count += len(edges)

    def _drop_inline(self, key):
        prior = self.inline_entries.pop(key, None)
        if prior is not None:
            self.inline_edge_count -= len(prior)

    def _remember_inline(self, key, edges):
        if self.max_entries > 0 and len(edges) <= self.max_edges:
            while self.inline_entries and (len(self.inline_entries) >= self.max_entries
                                           or self.inline_edge_count + len(edges) > self.max_edges):
                self._drop_inline(next(iter(self.inline_entries)))
            self.inline_entries[key] = edges
            self.inline_edge_count += len(edges)

    def read(self, source):
        blob = _blob_index(source)
        try:
            signature = detached_signature(source)
        except (OSError, ValueError):
            self._drop(source)
            raise
        inline_key = None
        encoded = None
        if blob:
            prior = self.entries.get(source)
            if prior is not None and prior[0] == signature:
                self.entries.move_to_end(source)
                self.hits += 1
                return prior[1]
            cached = self._read_disk(source, signature)
            if cached is not None:
                self.hits += 1
                self._remember(source, signature, cached)
                return cached
        else:
            # Inline rows are keyed by (identity, byte_length, sha256_digest)
            # in a separate bounded LRU so payload text is never retained in RAM.
            # Gate on digest.hex() == source.identity so corrupted rows and
            # oversized whitespace-padded $blob pointers never use inline cache.
            encoded = source.indexed.encode('utf-8')
            digest = hashlib.sha256(encoded).digest()
            if digest.hex() == source.identity:
                inline_key = (source.identity, len(encoded), digest)
                prior_inline = self.inline_entries.get(inline_key)
                if prior_inline is not None:
                    self.inline_entries.move_to_end(inline_key)
                    self.hits += 1
                    return prior_inline
        self._drop(source)
        self.misses += 1
        edges = tuple(set(detached_references(source)))
        if detached_signature(source) != signature:
            raise ValueError('Artifact changed while inspecting its reference edges.')
        # Malformed references already make the following detach fail closed;
        # reject here too so an arbitrary string cannot expand metadata storage.
        if any(not re.fullmatch('[a-f0-9]{64}', edge) for edge in edges):
            raise ValueError('Invalid retained resource reference.')
        self.bytes_read += signature[2] if blob else len(encoded)
        if blob:
            self._remember(source, signature, edges)
            self._stage_disk(source, signature, edges)
        elif inline_key is not None:
            self._remember_inline(inline_key, edges)
        return edges


async def marked_references_async(db, state):
    """Same conservative graph, with file/JSON work detached from the owner.

    The caller retains its app lock AND writer transaction across every await.
    No kind-based leaf assumption: even imported media bodies can contain edges.
    """
    if not db.in_transaction:
        raise ValueError('Resource marking requires writer exclusion.')
    states = state if isinstance(state, list) else [state]
    if any(isinstance(row, dict) and row.get('_viewRecoveryPending') for row in states):
        return None
    initial_roots = set(retained_references(db, state))
    pending = list(initial_roots)
    sources = {}
    while pending:
        identity = pending.pop()
        if identity in sources:
            continue
        try:
            source = detach(db, identity)
            pending.extend(await settle_worker(detached_references, source))
            sources[identity] = source
        except (OSError, ValueError, TypeError, KeyError, RecursionError):
            return None  # Uncertain reachability must never authorize deletion.
    # Defensive against a synchronous save hook that failed to honor app.lock.
    # Never apply an old mark to changed roots or a released writer boundary.
    if (not db.in_transaction or set(retained_references(db, state)) != initial_roots
            or any(isinstance(row, dict) and row.get('_viewRecoveryPending') for row in states)):
        return None
    try:
        if any(detach(db, identity) != source for identity, source in sources.items()):
            return None
    except ValueError:
        return None
    return set(sources)


def collect(db, state):
    """Mark all retained state/receipt references, including nested references."""
    owns_transaction = not db.in_transaction
    if owns_transaction:
        db.execute('BEGIN IMMEDIATE')
    marked = marked_references(db, state)
    if marked is None:
        if owns_transaction:
            db.rollback()
        return []
    return prune_marked(db, marked)


def prune_marked(db, marked, *, limit=None, candidates=None):
    """Prune using a mark computed under the same caller-owned writer lock."""
    if not db.in_transaction:
        raise ValueError('Resource pruning requires writer exclusion.')
    if candidates is None:
        candidates = (row[0] for row in db.execute('SELECT id FROM state_resources'))
    unmarked = (identity for identity in candidates if identity not in marked)
    stale = list(unmarked if limit is None else islice(unmarked, limit))
    db.executemany('DELETE FROM state_resources WHERE id=?', ((identity,) for identity in stale))
    # Files are deleted only after the caller commits the pruned references.
    return stale


def remove_files(db, identities):
    if db.in_transaction:
        raise ValueError('Commit index pruning before removing resource files.')
    directory = root(db)
    if directory:
        db.execute('BEGIN IMMEDIATE')
        try:
            for identity in identities:
                if not re.fullmatch('[a-f0-9]{64}', identity):
                    raise ValueError('Invalid resource identity.')
                # Another writer may have re-adopted this hash since collection.
                if not db.execute('SELECT 1 FROM state_resources WHERE id=?', (identity,)).fetchone():
                    (directory / (identity + '.json')).unlink(missing_ok=True)
        finally:
            db.rollback()  # only a lock; no data changes in this transaction


async def remove_files_async(db, identities):
    """Recheck re-adoption on the owner; settle bounded file work before unlock."""
    if db.in_transaction:
        raise ValueError('Commit index pruning before removing resource files.')
    directory = root(db)
    if directory is None or not identities:
        return {'filesRemoved': 0, 'bytesRemoved': 0}
    db.execute('BEGIN IMMEDIATE')
    try:
        paths = []
        for identity in identities:
            if not re.fullmatch('[a-f0-9]{64}', identity):
                raise ValueError('Invalid resource identity.')
            if not db.execute('SELECT 1 FROM state_resources WHERE id=?', (identity,)).fetchone():
                paths.append(directory / (identity + '.json'))

        def unlink():
            removed = {'filesRemoved': 0, 'bytesRemoved': 0}
            for path in paths:
                try:
                    size = path.lstat().st_size
                    path.unlink()
                except FileNotFoundError:
                    continue
                removed['filesRemoved'] += 1
                removed['bytesRemoved'] += size
            return removed

        return await settle_worker(unlink)
    finally:
        db.rollback()


def sweep_unindexed(db, state, iterator=None, *, limit=128):
    """Bound file inspection; exclude writers and refuse uncertain reachability.

    Return a live scandir cursor and counts. Callers close the cursor on shutdown.
    Only hash-named regular files and our atomic writer's temporary files qualify.
    """
    if db.in_transaction:
        raise ValueError('Orphan reconciliation requires a committed boundary.')
    db.execute('BEGIN IMMEDIATE')
    try:
        if marked_references(db, state) is None:
            if iterator is not None:
                iterator.close()
            return None, {'blocked': True, 'complete': False, 'inspected': 0, 'removed': 0}
        return sweep_unindexed_locked(db, iterator, limit=limit)
    finally:
        db.rollback()


def sweep_unindexed_locked(db, iterator=None, *, limit=128, unlink_limit=None):
    """Caller holds writer lock and has established a complete retained graph.

    ``limit`` bounds total directory entries inspected per lock hold (cheap PK
    lookups for retained files); ``unlink_limit``, when given, separately bounds
    actual filesystem ``unlink()`` syscalls per lock hold.
    """
    if not db.in_transaction:
        raise ValueError('Resource sweep requires writer exclusion.')
    try:
        directory = root(db)
        if directory is None or not directory.exists():
            return None, {'blocked': False, 'complete': True, 'inspected': 0, 'removed': 0}
        iterator = iterator or os.scandir(directory)
        inspected = removed = unlink_attempts = 0
        for _ in range(limit):
            if unlink_limit is not None and unlink_attempts >= unlink_limit:
                break
            entry = next(iterator, None)
            if entry is None:
                iterator.close()
                return None, {'blocked': False, 'complete': True, 'inspected': inspected, 'removed': removed}
            inspected += 1
            if not entry.is_file(follow_symlinks=False):
                continue
            identity = entry.name[:-5] if re.fullmatch('[a-f0-9]{64}\\.json', entry.name) else None
            temporary = entry.name.startswith('.checkpoint-')
            if identity and db.execute('SELECT 1 FROM state_resources WHERE id=?', (identity,)).fetchone():
                continue
            if identity or temporary:
                unlink_attempts += 1
                try:
                    Path(entry.path).unlink()
                except FileNotFoundError:
                    # A retained scandir cursor can still yield an entry that
                    # an earlier indexed-pruning batch already removed.
                    continue
                removed += 1
        return iterator, {'blocked': False, 'complete': False, 'inspected': inspected, 'removed': removed}
    except BaseException:
        if iterator is not None:
            iterator.close()
        raise
