"""Read-only catalog queries in a disposable process, using the canonical SQL.

Inputs are host-authorized scalar projections, never a client-supplied database
path or SQL statement. The worker owns and closes both pinned database views.
"""
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace


def file_id(path):
    stat = Path(path).stat()
    return [stat.st_dev, stat.st_ino]


def query_collections(operation):
    return ('workspace',) if operation == 'workspace_counts' else (
        ('root_navigation', 'workspace') if operation == 'pinned_navigation' else ('root_navigation',))


def durable_stamp(db, namespace=None, operation='chats', live=None):
    collections = query_collections(operation)
    local = [list(db.execute('SELECT revision FROM history_observation_revisions WHERE collection=?',
                            (name,)).fetchone() or (0,)) for name in collections]
    from .native_query_receipts import receipt
    native = [receipt(db, namespace, name, live or {}) for name in collections] if namespace is not None else []
    return [local, native]


class ShellQueryModel:
    def __init__(self, cache_home, *, keep_connection=False):
        self.home = Path(cache_home).resolve()
        self._keep_connection = bool(keep_connection)
        self._lock = threading.Lock()
        self._db = None
        self._db_key = None
        self._directory = None

    def close(self):
        with self._lock:
            self._close_locked()

    def _close_locked(self):
        db = self._db
        self._db = None
        self._db_key = None
        self._directory = None
        if db is not None:
            try:
                db.close()
            except sqlite3.Error:
                pass

    def _open_db(self, app_path, native):
        # Both databases are opened with ?mode=ro (OS/SQLite-enforced read-only on
        # main and history_native) without PRAGMA query_only=ON so connection-local
        # in-memory TEMP indexes (effective_root_index) remain available.
        db = sqlite3.connect(
            app_path.as_uri() + '?mode=ro',
            uri=True,
            timeout=.1,
            isolation_level=None,
            check_same_thread=not self._keep_connection,
        )
        try:
            db.execute('PRAGMA cache_size=-32000')
            db.execute('PRAGMA temp_store=MEMORY')
            db.execute('PRAGMA mmap_size=134217728')
            if native['path'] is not None:
                db.execute('ATTACH DATABASE ? AS history_native',
                    (Path(native['path']).as_uri() + '?mode=ro',))
        except BaseException:
            db.close()
            raise
        return db

    def project(self, inputs, *, check_budget=lambda: None):
        from . import history_directory_query as query
        from .history_directory import HistoryDirectory
        # The sole application database belongs to this host's cache home.
        # Native catalog paths are supplied only by its existing directory owner.
        app_path, native = self.home / 'app.sqlite3', inputs['native']
        def source_files():
            return [file_id(app_path), file_id(native['path']) if native['path'] else None]
        current_files = source_files()
        if current_files != inputs['files']:
            return {'status': 'retry', 'reason': 'source_changed'}
        with self._lock:
            db_key = (
                tuple(tuple(x) if isinstance(x, list) else x for x in current_files),
                native['path'],
                native['namespace'],
            )
            if self._keep_connection and self._db is not None and self._db_key == db_key:
                db = self._db
            else:
                if self._db is not None:
                    self._close_locked()
                db = self._open_db(app_path, native)
                if self._keep_connection:
                    self._db = db
                    self._db_key = db_key
                    self._directory = None
            started, cpu = time.monotonic(), time.thread_time()
            deadline = started + 10
            steps = 0
            commit_temp = False
            def progress():
                nonlocal steps
                steps += 10000
                check_budget()
                return int(time.monotonic() > deadline)
            try:
                db.set_progress_handler(progress, 10000)
                db.execute('BEGIN')
                receipt = durable_stamp(db, native['namespace'], inputs['operation'], inputs['live'])
                if receipt != inputs['durable'] or source_files() != inputs['files']:
                    return {'status': 'retry', 'reason': 'source_changed'}
                state = inputs['state']
                from .performance_diagnostics import PerformanceDiagnostics
                diagnostics = PerformanceDiagnostics()
                owner = SimpleNamespace(db=db, _state=state, performance_diagnostics=diagnostics)
                if self._keep_connection and self._directory is not None and self._directory.db is db:
                    directory = self._directory
                    directory.service = owner
                else:
                    directory = HistoryDirectory(owner, db=db, snapshot=True)
                    directory._native_path, directory._native_namespace = native['path'], native['namespace']
                    directory._allow_snapshot_temp = True
                    if self._keep_connection:
                        self._directory = directory
                directory._live_values = inputs['live']
                directory._live_external = frozenset(inputs.get('liveExternal', ()))
                directory._live_notices = inputs['notices']
                directory._frozen_state = state
                operation, args = inputs['operation'], inputs['args']
                if operation == 'chats':
                    value = query.chats(directory, state, section=args['section'])
                elif operation == 'workspace_counts':
                    value = query.workspace_counts(directory, state, archive=args['archive'],
                        age=args.get('age'), show_agent_created=args.get('showAgentCreated'))
                elif operation == 'pinned_navigation':
                    value = query.pinned_navigation(directory, state, args['workspaces'])
                elif operation == 'naming_candidates':
                    from .automatic_naming_query import candidate_page
                    value = candidate_page(directory, state, args['cursor'])
                else:
                    raise ValueError('Unknown directory read')
                check_budget()
                if not db.in_transaction:
                    # Pinned snapshot transaction was unexpectedly lost (e.g. interrupted).
                    # Never report completion with a receipt from a different snapshot.
                    if self._keep_connection:
                        self._close_locked()
                    return {'status': 'retry', 'reason': 'source_changed'}
                commit_temp = True
                return {'status': 'complete', 'durable': receipt, 'value': value,
                    'stats': {'vmSteps': steps, 'decodedRows': diagnostics.counters.get('directory.rows.decoded', 0),
                        'elapsedMs': (time.monotonic()-started)*1000, 'threadCpuMs': (time.thread_time()-cpu)*1000}}
            except BaseException:
                if self._keep_connection:
                    self._close_locked()
                raise
            finally:
                try:
                    db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    pass
                if self._keep_connection:
                    if self._db is db:
                        try:
                            if db.in_transaction:
                                if commit_temp:
                                    # Commit only in-memory TEMP tables and release the WAL read snapshot.
                                    db.execute('COMMIT')
                                else:
                                    db.execute('ROLLBACK')
                                    if self._directory is not None:
                                        from . import effective_index
                                        effective_index.invalidate(self._directory)
                        except sqlite3.Error:
                            self._close_locked()
                else:
                    db.close()
