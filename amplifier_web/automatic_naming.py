"""Idle, bounded naming of discovered chats; independent of read-only previews."""
import asyncio
from collections.abc import MutableMapping
import json
import sqlite3
import time

from .naming import directory_for, has_native_metadata, read
from .naming_backfill import BUSY, NamingBackfill, default_provider, unavailable_choices


class AttemptReceipts(MutableMapping):
    """Point access to durable attempt receipts, with no startup history cache."""
    def __init__(self, db):
        self.db = db

    def __getitem__(self, identity):
        row = self.db.execute('SELECT source FROM automatic_naming_attempts WHERE id=?', (identity,)).fetchone()
        if row is None:
            raise KeyError(identity)
        return row[0]

    def __setitem__(self, identity, source):
        self.db.execute('INSERT INTO automatic_naming_attempts VALUES (?,?) '
            'ON CONFLICT(id) DO UPDATE SET source=excluded.source', (identity, source))

    def __delitem__(self, identity):
        if not self.db.execute('DELETE FROM automatic_naming_attempts WHERE id=?', (identity,)).rowcount:
            raise KeyError(identity)

    def __iter__(self):
        return (row[0] for row in self.db.execute('SELECT id FROM automatic_naming_attempts'))

    def __len__(self):
        return self.db.execute('SELECT COUNT(*) FROM automatic_naming_attempts').fetchone()[0]


def idle(service):
    from .updates import new_work_paused
    state = service.state
    return (not service.closed and bool(service.queue_clients)
            and not state.get('sharedHistory', {}).get('loading')
            and not new_work_paused(state)
            and state.get('voice', {}).get('status') not in {'starting', 'connecting', 'connected', 'reconnecting'}
            and not any(row.get('status') in BUSY or row.get('configurationBusy') for row in state['sessions']))


class AutomaticNaming:
    BASE_SCAN_SECONDS = 15
    MAX_IDLE_BACKOFF_SECONDS = 300

    def __init__(self, service, *, provider_ready=None, clock=time.monotonic):
        self.service = service
        self.provider_ready = provider_ready or self._provider_ready
        self.scanning = False
        self.clock = clock
        self.next_scan = 0
        self.cursor = 0
        self._query_model = None
        self._last_scan_at = -self.BASE_SCAN_SECONDS
        self._idle_backoff = self.BASE_SCAN_SECONDS
        self._lap_stamp = None
        self._lap_seen_ids = set()
        # An interrupted or failed naming request is never retried at startup.
        # A changed transcript or naming policy makes a new attempt eligible.
        service.db.execute('CREATE TABLE IF NOT EXISTS automatic_naming_attempts (id TEXT PRIMARY KEY, source TEXT NOT NULL)')
        self.attempts = AttemptReceipts(service.db)
        service.db.commit()

    def close(self):
        model = self._query_model
        self._query_model = None
        if model is not None:
            model.close()

    def _current_stamp(self):
        directory = getattr(self.service, 'directory', None)
        if directory is None or self.service.db.in_transaction:
            return None
        try:
            from .automatic_naming_query import _stamp
            return _stamp(self.service, directory)
        except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
            return None

    async def _provider_ready(self, session):
        from .chat_helpers import resolve_helper_model
        from .provider_catalog import ProviderCatalog
        from .setup import SetupManager
        try:
            catalog = getattr(getattr(self.service, 'management', None), 'provider_catalog', None)
            if catalog is None:
                catalog = ProviderCatalog(self.service.data_dir / 'cache' / 'provider-catalogs.json')
            setup = SetupManager(self.service.data_dir, global_only=True, allow_missing_workspace=True, catalog=catalog)
            unavailable = unavailable_choices(session)
            if unavailable:
                resolved = await asyncio.to_thread(
                    resolve_helper_model, setup, session['workspace'], exclude_providers=unavailable,
                )
            else:
                resolved = await asyncio.to_thread(resolve_helper_model, setup, session['workspace'])
            return bool(resolved['configured'])
        except (OSError, ValueError):
            return False  # Account setup can make this eligible on a later pass.

    async def schedule(self):
        from .chat_helpers import read_settings
        if not read_settings(self.service.data_dir)['auto_name']:
            return
        now = self.clock()
        stamp_before = self._current_stamp()
        if stamp_before is not None and stamp_before != self._lap_stamp:
            # New or updated sessions cancel any idle backoff back to the normal 15s cadence.
            self._idle_backoff = self.BASE_SCAN_SECONDS
            self._lap_stamp = stamp_before
            self._lap_seen_ids.clear()
            self.next_scan = min(self.next_scan, self._last_scan_at + self.BASE_SCAN_SECONDS)
        if self.scanning or now < self.next_scan or not idle(self.service):
            return
        self.scanning = True
        try:
            backfill = getattr(self.service, 'naming_backfill', None)
            if backfill is None:
                backfill = self.service.naming_backfill = NamingBackfill(self.service)
            if backfill.running:
                return
            self._last_scan_at = self.clock()
            self.next_scan = self._last_scan_at + self.BASE_SCAN_SECONDS
            chosen = {}
            ready = {}
            # A 32-row result is bounded, but counting/sorting the catalog is
            # not. Run that scan off-loop with a warm read-only connection so an
            # idle naming tick cannot stall a foreground request or stream.
            from .automatic_naming_query import read_candidates
            if self._query_model is None:
                from .shell_query_model import ShellQueryModel
                self._query_model = ShellQueryModel(self.service.data_dir, keep_connection=True)
            status_out = {}
            window = await read_candidates(
                self.service,
                self.cursor,
                query_model=self._query_model,
                status_out=status_out,
            )
            if not idle(self.service):
                return
            read_ok = status_out.get('ok', True)
            from .session_identity import native_id, project
            window_ids = []
            had_unready_provider = False
            for session in window:
                self.cursor += 1
                window_ids.append((session['id'], project(session), native_id(session)))
                if session.get('nativeAvailable') is False or not has_native_metadata(session):
                    continue
                source = json.dumps([session.get('nativeRevision'), read(directory_for(self.service.data_dir, session)).get('name_policy_revision', 0)], sort_keys=True)
                if self.attempts.get(session['id']) == source or backfill.eligibility(session):
                    continue
                workspace = session.get('workspace')
                if workspace not in ready:
                    ready[workspace] = await self.provider_ready(session)
                if not ready[workspace]:
                    had_unready_provider = True
                    continue
                chosen[session['id']] = source
                if len(chosen) >= 2:
                    break
            if not read_ok:
                # Transient deferred/failed read: keep normal 15s cadence, do not back off.
                self._idle_backoff = self.BASE_SCAN_SECONDS
            elif not chosen and not had_unready_provider and stamp_before is not None:
                # Once a full lap over candidates finds zero eligible chats under an
                # unchanged catalog stamp, back off polling (15s -> 60s -> 120s -> 300s)
                # until the catalog stamp changes or a retry clears it.
                wrapped = not window_ids or len(window_ids) < 32 or any(
                    sid in self._lap_seen_ids for sid in window_ids
                )
                self._lap_seen_ids.update(window_ids)
                if wrapped and self._current_stamp() == stamp_before:
                    self._idle_backoff = min(
                        self.MAX_IDLE_BACKOFF_SECONDS,
                        max(60, self._idle_backoff * 2),
                    )
                    self.next_scan = self.clock() + self._idle_backoff
                    self._lap_seen_ids.clear()
            else:
                self._idle_backoff = self.BASE_SCAN_SECONDS
                self._lap_seen_ids.clear()
            async with self.service.lock:
                if not chosen or not idle(self.service) or backfill.running:
                    return
                _, identities = backfill.start({'ids': list(chosen), 'limit': 2})
                for identity in identities:
                    self.attempts[identity] = chosen[identity]
                self.service._publish_changes(sessions=set(identities), globals={'namingBackfill'})
                if identities:
                    self.service._task(self._run(backfill, identities, chosen))
        finally:
            self.scanning = False

    async def _run(self, backfill, identities, sources):
        retry = await backfill.run(identities, automatic=True)
        # Paused/busy work never consumed a provider attempt. The returned IDs
        # belong to this run, even if a manual backfill starts meanwhile.
        async with self.service.lock:
            for identity in retry:
                if self.attempts.get(identity) == sources[identity]:
                    self.attempts.pop(identity, None)
            if retry:
                self._idle_backoff = self.BASE_SCAN_SECONDS
                self._lap_seen_ids.clear()
            self.service.db.commit()
