"""One-time, rollback-preserving storage upgrade and bounded receipt retention."""
import asyncio
import json
import logging
import os
import sqlite3
import time

from .resource_files import collect, put, remove_files, root
from .state_storage import resource

RESULT_LIMIT = 200
RESULT_BYTES = 32_000_000
RESULT_DAYS = 30
RESULT_EXPIRY_BATCH = 32
# Exclude unresolved outcomes and receipt-only history before ordering candidates.
RESULT_CANDIDATE = """json_extract(value,'$.status') IN ('completed','failed')
    AND json_extract(value,'$.resultExpired') IS NOT 1
    AND (json_type(value,'$.result') IS NOT NULL OR json_type(value,'$.arguments') IS NOT NULL)
    AND json_type(value,'$.updatedAt') IN ('integer','real')"""
BACKGROUND_PRUNE_LIMIT = 4096
BACKGROUND_UNLINK_LIMIT = 128
BACKGROUND_EDGE_BATCH = 64
BACKGROUND_SWEEP_INTERVAL = 60
BACKGROUND_IDLE_MAX_INTERVAL = 600
# These bound actual additional work, not the number of snapshots seen. Normal
# chat progress can replace several small roots during one large initial mark.
BACKGROUND_CATCHUP_RESOURCES = 4096
BACKGROUND_CATCHUP_SECONDS = 5
BACKGROUND_DRAIN_SECONDS = 5


def _db_witness(db):
    # Combine external-commit data_version, main.schema_version (catches
    # same-connection DDL such as DROP/RENAME of durable root tables), and
    # same-connection DML total_changes.
    return (
        db.execute('PRAGMA data_version').fetchone()[0],
        db.execute('PRAGMA main.schema_version').fetchone()[0],
        db.total_changes,
    )


def _resources_sig(db):
    row = db.execute('SELECT COUNT(*), COALESCE(MAX(rowid), 0) FROM state_resources').fetchone()
    return (row[0], row[1]) if row is not None else (0, 0)


def _artifacts_dir_stamp(db):
    directory = root(db)
    try:
        st = os.stat(directory)
    except FileNotFoundError:
        return ('missing', str(directory))
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns)


def index_operations(db):
    db.execute("CREATE INDEX IF NOT EXISTS smart_tool_result_retention ON smart_tool_operations "
               "(json_extract(value,'$.updatedAt') DESC) WHERE " + RESULT_CANDIDATE)


def refresh_operations(db, state):
    smart = state.get('smartTools', {})
    for item in [*smart.get('operations', []), smart.get('inspectedOperation', {})]:
        row = db.execute('SELECT value FROM smart_tool_operations WHERE id=?', (item.get('id'),)).fetchone()
        if row:
            item.clear()
            item.update(json.loads(row[0]))


def trim_operations(db, state, *, expire_limit=None):
    """Keep small at-most-once receipts forever, recent full results within budget."""
    retained = size = 0
    expired = 0
    changed = False
    # The partial index skips receipt-only history and unresolved operations.
    cursor = db.execute("SELECT id FROM smart_tool_operations WHERE " + RESULT_CANDIDATE
                        + " ORDER BY json_extract(value,'$.updatedAt') DESC")
    for (identity,) in cursor:
        text = db.execute('SELECT value FROM smart_tool_operations WHERE id=?', (identity,)).fetchone()[0]
        operation = json.loads(text)
        fields = {key: operation[key] for key in ('result', 'arguments') if key in operation}
        if not fields:
            continue
        cost = sum(value.get('bytes', 0) if isinstance(value, dict) and '$resource' in value
                   else len(json.dumps(value).encode()) for value in fields.values())
        if (retained < RESULT_LIMIT and size + cost <= RESULT_BYTES
                and operation.get('updatedAt', time.time()) >= time.time() - RESULT_DAYS * 86400):
            retained += 1
            size += cost
            # Older receipts embedded full results. Externalize only what survives.
            for key, value in fields.items():
                if not (isinstance(value, dict) and '$resource' in value) and len(json.dumps(value)) > 16_000:
                    operation[key] = put(db, value)
        else:
            result = operation.get('result')
            if (operation.get('action') == 'smartTools.call' and operation.get('status') == 'failed'
                    and not operation.get('failureReason') and isinstance(result, dict)
                    and (result.get('isError') is True or '$resource' in result)):
                operation['failureReason'] = 'tool_error'
            for key in fields:
                operation.pop(key, None)
            operation['resultExpired'] = True
            operation['detail'] = 'Full result retention expired. The execution receipt remains; work is never replayed.'
            expired += 1
        encoded = json.dumps(operation)
        if encoded != text:
            db.execute('UPDATE smart_tool_operations SET value=? WHERE id=?', (encoded, identity))
            changed = True
        if expire_limit is not None and expired >= expire_limit:
            break
    if changed:
        refresh_operations(db, state)
    return {'expired': expired, 'changed': changed}


from .storage_layout import (
    STORAGE_LAYOUT_SUPPORTED_VERSION as STORAGE_LAYOUT_SUPPORTED_VERSION,
    check_storage_layout as check_storage_layout,
)


def upgrade(service):
    """Runs before accepting connections; keep the complete old DB for rollback."""
    db, state = service.db, service.state
    check_storage_layout(db)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_layout'").fetchone():
        return
    existing = db.execute('SELECT 1 FROM state WHERE id=1').fetchone()
    if existing:
        folder = service.data_dir / 'backups' / 'shared-storage-v1'
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        backup = folder / 'app.sqlite3'
        if not backup.exists():
            temporary = folder / 'app.sqlite3.pending'
            with sqlite3.connect(temporary) as target:
                db.backup(target)
            temporary.chmod(0o600)
            temporary.replace(backup)
    from .session_projection import migrate
    migrate(service.data_dir, state)
    for item in state.get('canvasArtifacts', []):
        reference = item.get('body', {}).get('$resource')
        if not reference:
            continue
        body = resource(db, reference)
        if 'mcp' in body:
            item['mcpState'] = put(db, body['mcp'])
            item['body'] = put(db, {key: value for key, value in body.items() if key != 'mcp'})
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='smart_tool_operations'").fetchone():
        index_operations(db)
        trim_operations(db, state)
    from .state_storage import normalize_state
    normalize_state(state, db)
    stale = collect(db, state)
    # Preserve existing IDs referenced by history, even when their original
    # serialization used different whitespace/key order.
    directory = root(db)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    from .host.storage import SessionStore
    if not db.in_transaction:
        db.execute('BEGIN IMMEDIATE')
    for identity, text in db.execute('SELECT id,value FROM state_resources'):
        value = json.loads(text)
        if isinstance(value, dict) and set(value) == {'$blob'}:
            continue
        SessionStore._atomic(directory / (identity + '.json'), text)
        db.execute('UPDATE state_resources SET value=? WHERE id=?', (json.dumps({'$blob': identity}), identity))
    from .session_projection import persist
    saved = persist(service.data_dir, state, service._view_cache)
    from .state_records import checkpoint
    checkpoint(db, saved)
    db.execute('CREATE TABLE storage_layout(version INTEGER NOT NULL)')
    db.execute('INSERT INTO storage_layout VALUES(1)')
    db.commit()
    remove_files(db, stale)
    # Startup migration is offline. Do not shrink multi-GB databases while the
    # server is accepting requests; ordinary retention reuses freed pages.
    if existing:
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        db.execute('VACUUM')
        db.execute('PRAGMA wal_checkpoint(TRUNCATE)')


def _reset_idle_gc_state(service):
    service._gc_clean_streak = 0
    service._gc_clean_witness = None
    service._gc_clean_resources = None
    service._gc_clean_scan_stamp = None


def _should_skip_idle_sweep(service, now):
    last = getattr(service, '_last_storage_sweep', None)
    if last is None:
        return False
    # Explicit test/caller resets (e.g. _last_storage_sweep = 0 or -1e30)
    # always bypass idle backoff and run immediately.
    if last <= 0:
        _reset_idle_gc_state(service)
        return now - last < BACKGROUND_SWEEP_INTERVAL
    if now - last < BACKGROUND_SWEEP_INTERVAL:
        return True
    try:
        db = service.db
        if db.in_transaction:
            return False
        dir_stamp = _artifacts_dir_stamp(db)
        if dir_stamp is None:
            return False
        res_sig = _resources_sig(db)
        witness = _db_witness(db)
    except (AttributeError, OSError, sqlite3.Error):
        return False
    clean_resources = getattr(service, '_gc_clean_resources', None)
    if clean_resources is not None and (res_sig, dir_stamp) != clean_resources:
        _reset_idle_gc_state(service)
        return False
    # If neither SQLite nor artifacts/ changed since the last clean completed
    # sweep, no new unreferenced resource or orphan file can exist.
    clean_witness = getattr(service, '_gc_clean_witness', None)
    if clean_witness is not None and (witness, dir_stamp) == clean_witness:
        from .performance_diagnostics import count
        count(service, 'storage.gc.sweepsSkipped')
        return True
    streak = getattr(service, '_gc_clean_streak', 0)
    interval = min(BACKGROUND_IDLE_MAX_INTERVAL, BACKGROUND_SWEEP_INTERVAL * (1 << streak))
    if now - last < interval:
        from .performance_diagnostics import count
        count(service, 'storage.gc.sweepsSkipped')
        return True
    return False


def maintenance(service):
    """Admit at most one owned sweep after committing the state snapshot.

    Synchronous callers retain the old synchronous boundary. Live services defer
    body traversal to workers and revalidate before taking deletion authority.
    """
    now = time.monotonic()
    if getattr(service, 'closed', False) or getattr(service, 'backup_in_progress', False):
        return
    task = getattr(service, '_storage_maintenance_task', None)
    if task is not None and not task.done():
        return
    if _should_skip_idle_sweep(service, now):
        return
    service._last_storage_sweep = now
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _maintenance_sync(service)
    else:
        service._storage_maintenance_task = loop.create_task(_maintenance_async(service))


def _roots(service):
    # A bound client is only a projection: it hides shared presentation fields
    # and all other clients. Retention must see every retained in-memory root.
    clients = getattr(service, 'clients', None)
    return [service._state, *clients.records.values()] if clients else service._state


def _prune(service, marked, *, limit=None, candidates=None, scan=True, sweep_limit=128, unlink_limit=None):
    from .resource_files import prune_marked, sweep_unindexed_locked
    if marked is None:
        scan = getattr(service, '_resource_scan', None)
        if scan is not None:
            scan.close()
            service._resource_scan = None
        service._resource_scan_status = {'blocked': True, 'complete': False, 'inspected': 0, 'removed': 0}
        service.db.rollback()
        return
    if scan:
        service._resource_scan, service._resource_scan_status = sweep_unindexed_locked(
            service.db, getattr(service, '_resource_scan', None),
            limit=sweep_limit, unlink_limit=unlink_limit)
    else:
        # EOF belongs to this pass only. Don't restart scandir on every remaining
        # indexed page, or repeatedly report the preceding page's removals.
        service._resource_scan_status = {'blocked': False, 'complete': True, 'inspected': 0, 'removed': 0}
    stale = prune_marked(service.db, marked, limit=limit, candidates=candidates)
    service.db.commit()
    return stale


def _finish(service, marked):
    stale = _prune(service, marked)
    if stale is not None:
        remove_files(service.db, stale)


async def _finish_async(service, marked, *, after='', scan=True, indexed=True):
    from .resource_files import remove_files_async
    # Keyset pages bound INSPECTED rows, not only successful deletions. Otherwise
    # each 1024 removals rescans an arbitrarily large retained prefix.
    candidates = ([row[0] for row in service.db.execute(
        'SELECT id FROM state_resources WHERE id>? ORDER BY id LIMIT ?',
        (after, BACKGROUND_PRUNE_LIMIT))] if marked is not None and indexed else [])
    stale = _prune(service, marked, candidates=candidates, scan=scan,
                   sweep_limit=BACKGROUND_PRUNE_LIMIT, unlink_limit=BACKGROUND_UNLINK_LIMIT)
    if stale is not None:
        complete = not indexed or len(candidates) < BACKGROUND_PRUNE_LIMIT
        # This is only a traversal cursor, never a mark or deletion authority.
        # Preserve progress if the drain budget ends in a retained-heavy prefix.
        # New rows behind it wait until the next wrap, with a fresh full proof.
        service._resource_prune_after = '' if complete else candidates[-1]
        removed = await remove_files_async(service.db, stale)
        edges = getattr(service, '_resource_edges', None)
        if stale and edges is not None and hasattr(edges, 'drop_ids'):
            await asyncio.to_thread(edges.drop_ids, stale)
        service._resource_scan_status['indexedRemoved'] = len(stale)
        service._resource_scan_status['indexedInspected'] = len(candidates)
        return {'indexedPruned': len(stale),
                'indexedFilesRemoved': (removed or {}).get('filesRemoved', 0),
                'indexedBytesRemoved': (removed or {}).get('bytesRemoved', 0),
                'unindexedFilesRemoved': service._resource_scan_status.get('removed', 0),
                'after': candidates[-1] if candidates else after,
                'complete': complete}
    return {}


def _maintenance_sync(service):
    from .resource_files import marked_references
    service.db.execute('BEGIN IMMEDIATE')
    try:
        _finish(service, marked_references(service.db, _roots(service)))
    except BaseException:
        service.db.rollback()
        raise


async def _maintenance_async(service):
    """Optimistic immutable-resource walk; only capture and prune hold app.lock.

    No writer transaction or application lock spans durable JSON/body reading.
    Before deletion, recheck every root and source index under the writer boundary.
    Bounded file deletion retains exclusion until its worker has settled.
    Catch-up budgets charge new resources/time, not snapshot counts. Reuse the
    conservative closure across a time-bounded drain, yielding between indexed
    pages and revalidating fresh roots before EACH deletion boundary.
    """
    from .resource_files import references, detach_many, ReferenceEdges, settle_worker
    from . import resource_roots
    from .performance_diagnostics import measure, count

    edges = getattr(service, '_resource_edges', None)
    if edges is None:
        data_dir = getattr(service, 'data_dir', None)
        cache_path = (data_dir / 'reference-edges.sqlite3') if data_dir is not None else None
        edges = service._resource_edges = ReferenceEdges(cache_path=cache_path)
    before = (edges.hits, edges.misses, edges.bytes_read)
    deferred = None
    reason = None
    catchups = 0
    catchup_resources = 0
    catchup_deadline = None
    drain_deadline = None
    after = getattr(service, '_resource_prune_after', '')
    complete = False
    scan_complete = False
    removed = {}
    clean_post_witness = None
    clean_post_resources = None
    scan_skipped_stamp = None
    started = time.monotonic()
    outcome = 'interrupted'
    stage = 'root-capture-unavailable'

    def live_roots():
        from .client_views import ClientRecord
        state = service._state
        if isinstance(state, dict) and state.get('_viewRecoveryPending'):
            return None
        clients = getattr(service, 'clients', None)
        records = list(clients.records.values()) if clients is not None else []
        if any(isinstance(row, dict) and dict.get(row, '_viewRecoveryPending') for row in records):
            return None
        # Mutable objects stay on the event-loop owner. This walks references
        # without decoding JSON or hydrating ColdRecords. Untouched ClientRecords
        # loaded from SQLite are disjoint trees whose references are cached once
        # and invalidated immediately on any write or mutable-container escape.
        with measure(service, 'storage.gc.roots.live', synchronous=True):
            live_list = [state]
            cached_records = []
            for record in records:
                if isinstance(record, ClientRecord) and not record._mutated:
                    cached_records.append(record)
                else:
                    live_list.append(record)
            counts = [0]
            walk_target = live_list if clients is not None else state
            found = set(references(walk_target, container_count=counts))
            total_containers = counts[0]
            for record in cached_records:
                entry = record._cached_refs
                if entry is None:
                    rec_counts = [0]
                    entry = (frozenset(references(record, container_count=rec_counts)), rec_counts[0])
                    record._cached_refs = entry
                total_containers += entry[1]
                if total_containers > 1_000_000:
                    raise ValueError('Resource reference graph exceeds the traversal limit.')
                found.update(entry[0])
            return found

    def durable_roots(snapshot):
        with measure(service, 'storage.gc.roots.durable', synchronous=True):
            return resource_roots.references(snapshot)

    def inspect(batch):
        with measure(service, 'storage.gc.body', synchronous=True):
            return {child for source in batch.values() for child in edges.read(source)}

    def unavailable():
        return service.closed or getattr(service, 'backup_in_progress', False)

    def db_witness():
        return _db_witness(service.db)

    def capture_clean_post():
        nonlocal clean_post_witness, clean_post_resources
        if (outcome == 'completed' and complete and scan_complete
                and not any(removed.values()) and not getattr(service, '_resource_prune_after', '')
                and not service.db.in_transaction):
            try:
                dir_stamp = _artifacts_dir_stamp(service.db)
                if dir_stamp is not None:
                    res_sig = _resources_sig(service.db)
                    # If this pass reused the prior unindexed scan stamp, only
                    # preserve cleanliness when artifacts/ and state_resources
                    # still match that exact stamp at completion.
                    if scan_skipped_stamp is not None and (dir_stamp, res_sig) != scan_skipped_stamp:
                        return
                    clean_post_witness = (_db_witness(service.db), dir_stamp)
                    clean_post_resources = (res_sig, dir_stamp)
            except (AttributeError, OSError, sqlite3.Error):
                pass

    async def finish(current, pre_witness=None, walk_witness=None):
        # Caller retains app.lock from the current live-root capture, with no
        # intervening await. Durable/index witnesses are checked in the writer
        # transaction before pruning; file cleanup retains the same exclusion.
        nonlocal valid, reason, stage, removed, deferred, outcome, after, complete, drain_deadline, scan_complete
        service.db.execute('BEGIN IMMEDIATE')
        try:
            cur_witness = None
            with measure(service, 'storage.gc.roots', synchronous=True):
                if valid and current is None:
                    valid, reason = False, 'presentation-recovery-pending'
                if valid and not (current | saved) <= sources.keys():
                    valid, reason = False, 'live-roots-changed'
                if valid:
                    # Only recapture the entire DB snapshot if an external
                    # writer (data_version), DDL (schema_version), or this
                    # connection (total_changes) modified SQLite before BEGIN IMMEDIATE.
                    cur_witness = db_witness()
                    if pre_witness is None or cur_witness != pre_witness:
                        if resource_roots.capture(service.db) != snapshot:
                            valid, reason = False, 'durable-roots-changed'
            if valid:
                # If ZERO writes occurred on app.sqlite3 from any connection
                # between walk start and BEGIN IMMEDIATE, every Detached entry
                # in sources is guaranteed unchanged. Otherwise revalidate all
                # sources in batched IN(...) chunks with a single root(db) call.
                if walk_witness is None or cur_witness != walk_witness:
                    try:
                        valid = detach_many(service.db, sources.keys()) == sources
                    except ValueError:
                        valid = False
                if not valid:
                    reason = 'resource-index-changed'
            # A slow revalidation/catch-up can use the remainder of the drain
            # budget. Do not admit another destructive batch after it expires.
            if valid and drain_deadline is not None and time.monotonic() >= drain_deadline:
                service.db.rollback()
                return
            stage = 'file-cleanup-unavailable'
            if drain_deadline is None:
                drain_deadline = time.monotonic() + BACKGROUND_DRAIN_SECONDS
            batch_result = await _finish_async(service, set(sources) if valid else None,
                                               after=after, scan=not scan_complete,
                                               indexed=not complete)
            scan_complete = service._resource_scan_status.get('complete', False)
            after = batch_result.pop('after', after)
            complete = batch_result.pop('complete', True)
            for key, value in batch_result.items():
                removed[key] = removed.get(key, 0) + value
            if not valid:
                deferred = {'deferred': True, 'reason': reason}
                service._resource_scan_status.update(deferred)
            else:
                service._storage_maintenance_error = None
                outcome = 'completed'
        except BaseException:
            service.db.rollback()
            raise

    try:
        async with service.lock:
            if unavailable():
                return
            clean_scan = getattr(service, '_gc_clean_scan_stamp', None)
            if (clean_scan is not None and getattr(service, '_resource_scan', None) is None
                    and not service.db.in_transaction):
                try:
                    if (_artifacts_dir_stamp(service.db), _resources_sig(service.db)) == clean_scan:
                        scan_complete = True
                        scan_skipped_stamp = clean_scan
                except (AttributeError, OSError, sqlite3.Error):
                    pass
            with measure(service, 'storage.gc.roots', synchronous=True):
                initial = live_roots()
                snapshot_witness = db_witness() if not service.db.in_transaction else None
                walk_start_witness = snapshot_witness
                snapshot = resource_roots.capture(service.db)
        stage = 'durable-roots-unavailable'
        saved = await settle_worker(durable_roots, snapshot) if initial is not None else set()
        if initial is not None:
            initial.update(saved)
        pending, sources = list(initial or ()), {}
        valid = initial is not None
        if not valid:
            reason = 'presentation-recovery-pending'
        while valid:
            while pending and valid:
                identities = set()
                while pending and len(identities) < BACKGROUND_EDGE_BATCH:
                    identity = pending.pop()
                    if identity not in sources:
                        identities.add(identity)
                if not identities:
                    continue
                if catchup_deadline is not None:
                    catchup_resources += len(identities)
                    if (catchup_resources > BACKGROUND_CATCHUP_RESOURCES
                            or time.monotonic() >= catchup_deadline):
                        valid, reason = False, 'root-catchup-budget'
                        break
                try:
                    async with service.lock:
                        if unavailable():
                            return
                        batch = detach_many(service.db, identities)
                    # One handoff for a small metadata batch, not one per retained
                    # file. Bodies still stay outside the app/writer boundary;
                    # the complete mark is revalidated before any deletion.
                    pending.extend(await settle_worker(inspect, batch))
                    sources.update(batch)
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    valid, reason = False, 'resource-body-unavailable'
            if not valid:
                break
            # A save can replace a large immutable session snapshot while we
            # walk. Extend the conservative mark, including the new closure,
            # instead of requiring an idle interval for the entire first walk.
            stage = 'root-capture-unavailable'
            async with service.lock:
                if unavailable():
                    return
                if drain_deadline is not None and time.monotonic() >= drain_deadline:
                    return
                # After page 1 validates and completes the unindexed scan, a
                # subsequent keyset page whose candidates are all already in
                # `sources` cannot prune any row. Advance the cursor directly
                # without re-walking live_roots() or opening a writer transaction.
                continue_drain = None
                if (outcome == 'completed' and scan_complete and not complete
                        and not service.db.in_transaction):
                    next_candidates = [
                        row[0] for row in service.db.execute(
                            'SELECT id FROM state_resources WHERE id>? ORDER BY id LIMIT ?',
                            (after, BACKGROUND_PRUNE_LIMIT),
                        )
                    ]
                    if all(cid in sources for cid in next_candidates):
                        after = next_candidates[-1] if next_candidates else ''
                        complete = len(next_candidates) < BACKGROUND_PRUNE_LIMIT
                        service._resource_prune_after = '' if complete else after
                        if complete:
                            capture_clean_post()
                            return
                        walk_start_witness = None
                        continue_drain = True
                if continue_drain is None:
                    current = live_roots()
                    cur_db_witness = db_witness() if not service.db.in_transaction else None
                    if snapshot_witness is not None and cur_db_witness == snapshot_witness:
                        final_snapshot = snapshot
                    else:
                        final_snapshot = resource_roots.capture(service.db)
                    if (current is not None and final_snapshot == snapshot
                            and (current | saved) <= sources.keys()):
                        # Nothing can mutate live roots before finish takes its
                        # writer boundary. Rewalking the same graph adds no proof.
                        await finish(current, pre_witness=cur_db_witness, walk_witness=walk_start_witness)
                        if not valid or (complete and scan_complete) or time.monotonic() >= drain_deadline:
                            capture_clean_post()
                            return
                        # finish's file worker settled before releasing app/writer
                        # exclusion. A new page must capture roots again after yield.
                        walk_start_witness = None
                        continue_drain = True
                    else:
                        continue_drain = False
            if continue_drain:
                await asyncio.sleep(0)
                continue
            if current is None:
                valid, reason = False, 'presentation-recovery-pending'
                break
            if catchup_deadline is None:
                catchup_deadline = time.monotonic() + BACKGROUND_CATCHUP_SECONDS
            if time.monotonic() >= catchup_deadline:
                valid, reason = False, 'root-catchup-budget'
                break
            if final_snapshot != snapshot:
                stage = 'durable-roots-unavailable'
                saved = await settle_worker(durable_roots, final_snapshot)
                snapshot = final_snapshot
                snapshot_witness = cur_db_witness
                walk_start_witness = None
            pending = list((current | saved) - sources.keys())
            if time.monotonic() >= catchup_deadline:
                valid, reason = False, 'root-catchup-budget'
                break
            catchups += 1
        async with service.lock:
            if unavailable():
                return
            current = live_roots() if valid else None
            await finish(current)
    except asyncio.CancelledError:
        outcome = 'cancelled'
        raise  # Detached readers have settled; no writer boundary is retained.
    except Exception as exc:
        service._storage_maintenance_error = type(exc).__name__
        scan = getattr(service, '_resource_scan', None)
        if scan is not None:
            scan.close()
            service._resource_scan = None
        deferred = {'deferred': True, 'reason': stage}
        service._resource_scan_status = {'blocked': True, 'complete': False,
                                        'inspected': 0, 'removed': 0, **deferred}
        logging.getLogger(__name__).warning('Storage maintenance deferred.', exc_info=True)
    finally:
        if deferred is not None:
            outcome = 'deferred'
            count(service, 'storage.gc.rootsDeferred')
        if outcome == 'completed':
            count(service, 'storage.gc.passesCompleted')
            for key in ('indexedPruned', 'indexedFilesRemoved', 'indexedBytesRemoved', 'unindexedFilesRemoved'):
                count(service, 'storage.gc.' + key, removed.get(key, 0))
            if clean_post_witness is not None and clean_post_resources is not None:
                service._gc_clean_witness = clean_post_witness
                service._gc_clean_resources = clean_post_resources
                service._gc_clean_scan_stamp = (clean_post_resources[1], clean_post_resources[0])
                service._gc_clean_streak = min(getattr(service, '_gc_clean_streak', 0) + 1, 4)
            else:
                _reset_idle_gc_state(service)
        else:
            _reset_idle_gc_state(service)
        count(service, 'storage.gc.rootCatchups', catchups)
        diagnostics = getattr(service, 'performance_diagnostics', None)
        if diagnostics is not None:
            diagnostics.record_storage_collection(outcome=outcome,
                reason=deferred['reason'] if deferred else None,
                elapsed_ms=(time.monotonic() - started) * 1000,
                catchups=catchups, **removed)
        count(service, 'storage.gc.edgeHits', edges.hits - before[0])
        count(service, 'storage.gc.edgeMisses', edges.misses - before[1])
        count(service, 'storage.gc.bodyBytesRead', edges.bytes_read - before[2])
        try:
            await settle_worker(edges.flush)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass


async def close_maintenance(service):
    task = getattr(service, '_storage_maintenance_task', None)
    if task is not None:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        service._storage_maintenance_task = None
    edges = getattr(service, '_resource_edges', None)
    if edges is not None and hasattr(edges, 'close'):
        edges.close()
