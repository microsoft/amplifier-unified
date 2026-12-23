"""Bounded process-local timings, never conversation content or persisted state.

Operation timings are inclusive and can overlap. Event-loop delay includes host
suspension and CPU scheduling; it is evidence of delay, not a cause attribution.
Stack sampling remains the separate opt-in profiling facility.
"""
import asyncio
from collections import deque
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from functools import wraps
from functools import lru_cache
import gc
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
try:
    import resource
except ImportError:  # Windows does not provide Unix resource module.
    resource = None
import threading
import time
import uuid


# Observation only. Neither context participates in Work or permission decisions.
TOOL_TIMING = ContextVar('unified_tool_timing', default=None)
BRIDGE_TIMING = ContextVar('unified_bridge_timing', default=None)
# Explicit opt-in, inherited at startup by both host and worker. Ordinary work
# must not pay for extra telemetry frames before overhead is qualified there.
TIMING_ENABLED = os.environ.get('AMPLIFIER_RUNTIME_TIMING') == '1'
TIMING_MARKS = frozenset({
    'start', 'origin.start', 'origin.end', 'check.start', 'check.end',
    'body.start', 'body.end', 'end', 'write.start', 'write.end', 'received',
    'resumed', 'dequeued', 'handler.start', 'handler.end', 'reply.start',
    'reply.end', 'lock.start', 'lock.end', 'checkpoint.start', 'checkpoint.end',
    'history.refresh.start', 'history.refresh.end', 'history.copy.start',
    'history.copy.end', 'history.read.start', 'history.read.end',
    'context.start', 'context.end', 'store.start', 'store.end',
    'continuity.start', 'continuity.end', 'host.observed',
    'speech.stopped', 'transcript.ready', 'host.admitted',
    'target.resolved', 'reach.dispatch.start', 'reach.dispatched', 'receipt.recorded', 'delegation.completed',
    'lease.start', 'lease.ack', 'reach.start', 'reach.end',
})
REACH_TIMING_KEYS = frozenset({
    'capture_ms', 'encode_ms', 'settle_ms', 'wait_ms', 'execute_ms', 'total_ms', 'bytes',
})
REACH_OPERATIONS = frozenset({
    'desktop.observe', 'desktop.action', 'desktop.targets', 'desktop.displays', 'desktop.foreground',
    'browser.observe', 'browser.action', 'browser.targets', 'browser.profiles', 'browser.open', 'browser.close',
    'operations.batch', 'operations.get', 'control.status', 'control.stop', 'control.resume',
    'control.wait_ready', 'control.begin', 'control.activity', 'system.info', 'system.capabilities',
    'system.connection', 'files.read', 'files.write', 'files.list', 'process.run', 'process.start',
    'environment.create', 'environment.list', 'environment.close',
    'amplifier_reach_perform', 'amplifier_reach_decide', 'amplifier_reach_call', 'reach.other',
})
PREPARATION_PHASES = frozenset({'provider.hooks', 'context.view', 'context.factory',
                               'surface.prepare', 'provider.budget', 'provider.refit'})


@lru_cache(maxsize=1)
def clock_domain():
    """Comparable only on a verified common Linux boot AND time namespace.

    Failure means unknown, not a guessed clock offset. Wall time is never used
    for phase subtraction. Hashes avoid exporting host/namespace identifiers.
    """
    try:
        if time.get_clock_info('monotonic').implementation != 'clock_gettime(CLOCK_MONOTONIC)':
            return None
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        namespace = os.readlink('/proc/self/ns/time')
        offsets = Path('/proc/self/timens_offsets').read_text()
        return hashlib.sha256(f'{boot}\n{namespace}\n{offsets}'.encode()).hexdigest()
    except (OSError, ValueError):
        return None


def timing_identity(value):
    return value if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.:-]{1,200}', value) else None


def timing_metadata(value):
    """Bounded, detached wire facts. They are never authority or tool results."""
    if not isinstance(value, dict):
        return {}
    result = {}
    for key in ('invocationId', 'toolCallId', 'runtimeSessionId', 'generationId', 'bridgeId', 'operation'):
        item = timing_identity(value.get(key))
        if item is not None:
            result[key] = item
    if type(value.get('kind')) is str and value['kind'] in {'tool', 'bridge', 'host.bridge', 'checkpoint', 'preparation', 'voice.copilot', 'reach.op'}:
        result['kind'] = value['kind']
    if result.get('kind') == 'preparation' and result.get('operation') not in PREPARATION_PHASES:
        result.pop('operation', None)
    if result.get('kind') == 'preparation' and type(value.get('iteration')) is int and 0 <= value['iteration'] < 2**31:
        result['iteration'] = value['iteration']
    if result.get('kind') == 'reach.op':
        if result.get('operation') not in REACH_OPERATIONS:
            result['operation'] = 'reach.other'
        if isinstance(value.get('reachTimings'), dict):
            reach_timings = {
                key: item for key, item in value['reachTimings'].items()
                if key in REACH_TIMING_KEYS and type(item) in {int, float} and 0 <= item < 2**63
            }
            if reach_timings:
                result['reachTimings'] = reach_timings
    if type(value.get('outcome')) is str and value['outcome'] in {'completed', 'failed', 'cancelled', 'denied'}:
        result['outcome'] = value['outcome']
    domain = value.get('clockDomain')
    if isinstance(domain, str) and re.fullmatch('[a-f0-9]{64}', domain):
        result['clockDomain'] = domain
    marks = value.get('marks')
    if isinstance(marks, dict):
        result['marks'] = {key: item for key, item in marks.items()
                           if key in TIMING_MARKS and type(item) is int and 0 <= item < 2**63}
    return result


class PhaseTiming:
    def __init__(self, **facts):
        self.facts = timing_metadata(facts)
        self.facts.pop('clockDomain', None)
        domain = clock_domain()
        if domain:
            self.facts['clockDomain'] = domain
        self.marks = {}
        self.outcome = 'completed'
        self.task = asyncio.current_task()
        self.active = True

    def mark(self, name):
        if name in TIMING_MARKS:
            self.marks[name] = time.monotonic_ns()

    def snapshot(self, outcome=None):
        return {**self.facts, 'marks': dict(self.marks), 'outcome': outcome or self.outcome}


def active_bridge():
    timing = BRIDGE_TIMING.get()
    return timing if timing and timing.active and timing.task is asyncio.current_task() else None


def active_tool(coordinator=None):
    scope = TOOL_TIMING.get()
    if (scope and scope['active'] and scope['task'] is asyncio.current_task()
            and (coordinator is None or scope['coordinator'] is coordinator)):
        # A context inherited by a nested/background task is not its call ID.
        dispatch = getattr(scope['coordinator'], '_tool_dispatch_contexts', {}).get(asyncio.current_task())
        if dispatch is scope['dispatch'] and dispatch.get('tool_call_id') == scope['call']:
            return scope['timing']
    return None


@contextmanager
def tool_scope(coordinator, name):
    """One invocation, including origin revalidation bridges, with no extra RPC."""
    emit = coordinator.get_capability('web.performance.emit')
    dispatch = getattr(coordinator, '_tool_dispatch_contexts', {}).get(asyncio.current_task())
    call = timing_identity(dispatch.get('tool_call_id')) if isinstance(dispatch, dict) else None
    timing = PhaseTiming(kind='tool', operation=name,
                         runtimeSessionId=coordinator.session_id,
                         **({'toolCallId': call} if call else {}),
                         invocationId=uuid.uuid4().hex) if TIMING_ENABLED and callable(emit) else None
    if timing:
        source = coordinator.get_capability('web.performance.scope')
        if callable(source):
            timing.facts.update({key: value for key, value in timing_metadata(source()).items()
                                 if key in {'runtimeSessionId', 'generationId'}})
    scope = {'timing': timing, 'task': asyncio.current_task(), 'coordinator': coordinator,
             'dispatch': dispatch, 'call': call, 'active': True}
    token = TOOL_TIMING.set(scope if timing and call else None)
    outcome = 'completed'
    try:
        if timing:
            timing.mark('start')
        yield timing
    except BaseException as exc:
        outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed'
        raise
    finally:
        scope['active'] = False
        TOOL_TIMING.reset(token)
        if timing:
            timing.mark('end')
            try:
                emit(timing.snapshot(outcome if outcome != 'completed' else None))
            except Exception:
                pass  # Observability must not replace an outcome.


def mark(timing, name):
    if timing is not None:
        timing.mark(name)


def preparation_timing(coordinator, operation):
    """Existing opt-in transport, fixed phases only; never inspect request data."""
    if not TIMING_ENABLED or operation not in PREPARATION_PHASES:
        return None, None
    emit = coordinator.get_capability('web.performance.emit')
    if not callable(emit):
        return None, None
    timing = PhaseTiming(kind='preparation', operation=operation,
                         runtimeSessionId=coordinator.session_id,
                         invocationId=uuid.uuid4().hex)
    scope = coordinator.get_capability('web.performance.scope')
    try:
        if callable(scope):
            timing.facts.update({key: value for key, value in timing_metadata(scope()).items()
                                 if key in {'runtimeSessionId', 'generationId'}})
    except Exception:
        pass
    timing.mark('start')
    return timing, emit


def finish_preparation(timing, emit, outcome='completed'):
    if timing is not None:
        timing.mark('end')
        try:
            emit(timing.snapshot(outcome))
        except Exception:
            pass


def time_preparation(coordinator, operation, method):
    if not TIMING_ENABLED:
        return method

    @wraps(method)
    async def observed(*args, **kwargs):
        timing, emit = preparation_timing(coordinator, operation)
        outcome = 'completed'
        try:
            return await method(*args, **kwargs)
        except BaseException as exc:
            outcome = 'cancelled' if isinstance(exc, asyncio.CancelledError) else 'failed'
            raise
        finally:
            finish_preparation(timing, emit, outcome)
    return observed


def install_preparation_timing(coordinator):
    """Observe the existing Python context and native hook boundaries once.

    Prefer registered request-view capabilities, which the loop calls directly.
    Keep the object-method fallback for contexts without an observable capability;
    wrapping both would double-count capabilities that delegate to that method.
    Only ordinary Python async boundaries are wrapped.
    Native hook callbacks may run in different Python task contexts. Emit
    separate boundary observations, not an incorrectly paired elapsed span.
    A short-circuit has no end observation. Correlation requires matching
    session/generation/iteration and proof of one foreground request window.
    """
    if not TIMING_ENABLED or coordinator.get_capability('web.performance.preparation'):
        return
    coordinator.register_capability('web.performance.preparation', True)
    capability_view = False
    for name in ('context.request_retention', 'context.measured_request_view'):
        method = coordinator.get_capability(name)
        if inspect.iscoroutinefunction(method):
            try:
                coordinator.register_capability(name, time_preparation(coordinator, 'context.view', method))
            except (AttributeError, TypeError):
                pass  # An immutable registry retains its original capability.
            else:
                capability_view = True
    context = coordinator.get('context')
    if isinstance(getattr(context, '__dict__', None), dict):
        method = getattr(context, 'get_messages_for_request', None)
        if not capability_view and inspect.iscoroutinefunction(method):
            try:
                context.get_messages_for_request = time_preparation(coordinator, 'context.view', method)
            except (AttributeError, TypeError):
                pass  # A read-only/native context does not expose this probe.
        factory = vars(context).get('_system_prompt_factory')
        if inspect.iscoroutinefunction(factory):
            try:
                context._system_prompt_factory = time_preparation(coordinator, 'context.factory', factory)
            except (AttributeError, TypeError):
                pass
    from amplifier_core import HookResult
    def boundary(name, data):
        timing, emit = preparation_timing(coordinator, 'provider.hooks')
        if timing is not None:
            timing.marks.clear()
            timing.mark(name)
            iteration = data.get('iteration')
            if type(iteration) is int and 0 <= iteration < 2**31:
                timing.facts['iteration'] = iteration
            try:
                emit(timing.snapshot())
            except Exception:
                pass
    async def start(event, data):
        boundary('start', data)
        return HookResult()
    async def end(event, data):
        boundary('end', data)
        return HookResult()
    coordinator.hooks.register('provider:request', start, priority=-10000,
                               name='unified-preparation-start')
    coordinator.hooks.register('provider:request', end, priority=10000,
                               name='unified-preparation-end')


def _serialization_shape(full, owners, identities):
    """Count resident containers only, without resolving cold or custom values."""
    fields = (
        ('messages', 'messageOwners', 'messageColdOwners', 'messageUnavailableOwners'),
        ('nodes', 'nodeOwners', 'nodeColdOwners', 'nodeUnavailableOwners'),
        ('retiredReceipts', 'receiptOwners', 'receiptColdOwners', 'receiptUnavailableOwners'),
        ('workers', 'workerOwners', 'workerColdOwners', 'workerUnavailableOwners'),
    )
    facts = {'scope': 'full' if full else 'explicit', 'owners': len(identities),
             **{key: 0 for keys in fields for key in keys}}
    missing = object()
    for identity in identities:
        row = dict.get(owners, identity)
        # ColdRecord.get/__getitem__ may load a body. Bypass mapping overrides;
        # execution dictionaries and counted lists must be exact builtins.
        if isinstance(row, dict):
            tree = dict.get(row, 'execution', missing)
            cold = dict.get(row, '_coldFields')
            values = (dict.get(row, 'messages', missing),
                      dict.get(tree, 'nodes', missing) if type(tree) is dict else missing,
                      dict.get(tree, 'retiredUsageNodes', missing) if type(tree) is dict else missing,
                      dict.get(row, 'workers', missing))
        else:
            tree = missing
            cold = None
            values = (missing,) * 4
        frozen = tuple(type(cold) is dict and key in cold
                       and (key != 'execution' or tree is missing)
                       for key in ('messages', 'execution', 'execution', 'workers'))
        for keys, value, is_cold in zip(fields, values, frozen):
            if type(value) is list:
                facts[keys[0]] += len(value)
                facts[keys[1]] += 1
            else:
                facts[keys[2 if value is missing and is_cold else 3]] += 1
    return facts


def _read_proc_io():
    path = Path('/proc/self/io')
    if not path.exists():
        return None
    try:
        out = {}
        for line in path.read_text().splitlines():
            if ':' in line:
                key, value = line.split(':', 1)
                out[key.strip()] = int(value.strip())
        return out
    except (OSError, ValueError):
        return None


def _lag_bucket(delay_ms):
    if delay_ms < 10:
        return 'lt10'
    if delay_ms < 25:
        return '10_25'
    if delay_ms < 50:
        return '25_50'
    if delay_ms < 100:
        return '50_100'
    if delay_ms < 250:
        return '100_250'
    if delay_ms < 500:
        return '250_500'
    return 'ge500'


class PerformanceDiagnostics:
    def __init__(self):
        self.operations = {}
        self.counters = {}
        self.byte_counters = {}
        self.slow = deque(maxlen=60)
        self.lag = deque(maxlen=60)
        self.lag_histogram = {
            'samples': 0, 'blockedMs': 0.0,
            'buckets': {'lt10': 0, '10_25': 0, '25_50': 0, '50_100': 0, '100_250': 0, '250_500': 0, 'ge500': 0},
        }
        self.lock_hold = {'count': 0, 'totalMs': 0.0, 'maxMs': 0.0}
        # Lock-free GC pause accumulators: gc.callbacks may fire on any thread
        # while self.lock is already held, so the callback must never acquire locks.
        self._gc_count = 0
        self._gc_total_ms = 0.0
        self._gc_max_ms = 0.0
        self._gc_started = None
        self._gc_callback = None
        self.resource_rebuilds = deque(maxlen=60)
        self.projection_failures = deque(maxlen=16)
        self.shell_queries = deque(maxlen=60)
        self.runtime_timings = deque(maxlen=120)
        self.storage_collection = None
        self.resource_rebuild_counts = {'total': 0, 'byReason': {}, 'byResource': {}}
        self.lock = threading.Lock()
        self.task = None
        self.started = time.time()
        self._perf_log_path = os.environ.get('AMPLIFIER_PERF_LOG') or None
        self._last_io = None

    @contextmanager
    def measure(self, name, *, synchronous=False, session_id=None, serialization=None):
        started, wall = time.monotonic(), time.time()
        cpu = time.thread_time() if synchronous else None
        shape = (_serialization_shape(*serialization)
                 if name == 'state.serialize' and serialization is not None else {})
        del serialization  # Only detached fixed scalars survive the measured call.
        try:
            yield
        finally:
            elapsed = (time.monotonic() - started) * 1000
            cpu_ms = (time.thread_time() - cpu) * 1000 if cpu is not None else None
            row = {'operation': name, 'at': wall, 'elapsedMs': round(elapsed, 2), **shape}
            if cpu_ms is not None:
                row['threadCpuMs'] = round(cpu_ms, 2)
            if isinstance(session_id, str):
                row['sessionId'] = session_id[:200]
            with self.lock:
                if name in self.operations or len(self.operations) < 64:
                    summary = self.operations.setdefault(name, {'count': 0, 'totalMs': 0, 'maxMs': 0})
                    summary['count'] += 1
                    summary['totalMs'] += elapsed
                    summary['maxMs'] = max(summary['maxMs'], elapsed)
                    if cpu_ms is not None:
                        summary['threadCpuTotalMs'] = summary.get('threadCpuTotalMs', 0.0) + cpu_ms
                if elapsed >= 100:
                    self.slow.append(row)

    def increment(self, name, amount=1):
        with self.lock:
            if name in self.counters or len(self.counters) < 64:
                self.counters[name] = self.counters.get(name, 0) + amount

    def record_bytes(self, name, amount):
        if not amount:
            return
        with self.lock:
            if name in self.byte_counters or len(self.byte_counters) < 64:
                self.byte_counters[name] = self.byte_counters.get(name, 0) + int(amount)

    def record_lock_hold(self, elapsed_ms):
        with self.lock:
            self.lock_hold['count'] += 1
            self.lock_hold['totalMs'] += elapsed_ms
            if elapsed_ms > self.lock_hold['maxMs']:
                self.lock_hold['maxMs'] = elapsed_ms

    def record_runtime_timing(self, session_id, value):
        row = timing_metadata(value)
        if row.get('kind') and row.get('marks'):
            row['sessionId'] = session_id
            row['observedAt'] = time.time()
            if row['kind'] == 'preparation':
                # Compare this receipt with worker marks only when domains
                # match. Wall clocks and an absent domain prove no IPC delay.
                row['hostClockDomain'] = clock_domain()
                row['marks']['host.observed'] = time.monotonic_ns()
            with self.lock:
                self.runtime_timings.append(row)

    def record_lag(self, delay):
        delay_ms = max(0.0, delay * 1000)
        bucket = _lag_bucket(delay_ms)
        with self.lock:
            self.lag_histogram['samples'] += 1
            self.lag_histogram['blockedMs'] += delay_ms
            self.lag_histogram['buckets'][bucket] += 1
            if delay >= 0.1:
                self.lag.append({'at': time.time(), 'delayMs': round(delay_ms, 2)})

    def record_storage_collection(self, *, outcome, reason, elapsed_ms, catchups,
                                  indexedPruned=0, indexedFilesRemoved=0,
                                  indexedBytesRemoved=0, unindexedFilesRemoved=0):
        """Latest bounded collector facts; no artifact identities or paths.

        Byte counts describe successful indexed-file unlinks, not filesystem free
        space. Interrupted/cancelled passes can have partially removed files;
        only completed-pass counts establish measured reclamation here.
        """
        with self.lock:
            self.storage_collection = {'at': time.time(), 'outcome': outcome,
                'reason': reason, 'elapsedMs': round(elapsed_ms, 2), 'rootCatchups': catchups,
                'indexedPruned': indexedPruned, 'indexedFilesRemoved': indexedFilesRemoved,
                'indexedBytesRemoved': indexedBytesRemoved, 'unindexedFilesRemoved': unindexedFilesRemoved,
                'removalCountsComplete': outcome == 'completed'}

    def storage_collection_snapshot(self):
        """Bounded detached read for storage controls, without unrelated diagnostics."""
        with self.lock:
            return dict(self.storage_collection) if self.storage_collection is not None else None

    def record_resource_rebuild(self, resource, package, reasons, globals_changed):
        """Call-site enums only; page keys and their values never enter diagnostics."""
        with self.lock:
            self.resource_rebuild_counts['total'] += 1
            for field, names in (('byReason', reasons), ('byResource', (resource,))):
                counts = self.resource_rebuild_counts[field]
                for name in names:
                    if name in counts or len(counts) < 64:
                        counts[name] = counts.get(name, 0) + 1
            self.resource_rebuilds.append({'at': time.time(), 'resource': resource,
                'package': package, 'reasons': tuple(reasons), 'changedGlobals': tuple(globals_changed)})

    def record_projection_failure(self, reason, failure, *, session_id=None):
        """Fixed worker facts and the host's requested chat ID, never sources."""
        from .history_projection_failure import sanitize_failure
        from .history_projection_process import REASONS
        value = sanitize_failure(failure)
        if value is not None and reason in REASONS:
            # Identity comes from the admitting host, not the worker's payload.
            # Multiple queued reads may finish after the viewer switches chats.
            if isinstance(session_id, str):
                value['sessionId'] = session_id[:200]
            with self.lock:
                self.projection_failures.append({'at': time.time(), 'reason': reason, **value})

    def record_shell_query(self, operation, section, queued_at, started_at, result, *, accepted,
                           completed_at=None, disposition=None):
        """Bounded scheduling facts; no page keys, query text or source paths."""
        if operation not in {'chats', 'workspace_counts', 'pinned_navigation'}:
            return
        section = section if section in {'recent', 'shortcuts', 'pinned', 'search'} else None
        stats = result.get('stats', {})
        row = {'at': time.time(), 'operation': operation, 'section': section,
               'queueWaitMs': round(max(0, started_at - queued_at) * 1000, 2),
               'readMs': round(max(0, time.monotonic() - started_at) * 1000, 2),
               'accepted': bool(accepted)}
        from .history_projection_process import REASONS
        reason = result.get('reason')
        if isinstance(reason, str) and reason in REASONS:
            row['reason'] = reason
        if disposition in ('accepted', 'no_interest', 'retired', 'stale', 'retry'):
            row['disposition'] = disposition
        if completed_at is not None:
            row['ownerWaitMs'] = round(max(0, time.monotonic() - completed_at) * 1000, 2)
        for key in ('vmSteps', 'decodedRows', 'elapsedMs', 'threadCpuMs'):
            value = stats.get(key)
            if type(value) in (int, float) and 0 <= value < float('inf'):
                row[key] = round(value, 2)
        from .history_projection_failure import sanitize_failure
        failure = sanitize_failure(result.get('failure'))
        if failure is not None:
            row['failure'] = failure
        with self.lock:
            self.shell_queries.append(row)

    def _on_gc(self, phase, info):
        if info.get('generation') != 2:
            return
        if phase == 'start':
            self._gc_started = time.monotonic()
        elif phase == 'stop':
            started = self._gc_started
            self._gc_started = None
            if started is not None:
                elapsed_ms = (time.monotonic() - started) * 1000
                self._gc_count += 1
                self._gc_total_ms += elapsed_ms
                if elapsed_ms > self._gc_max_ms:
                    self._gc_max_ms = elapsed_ms

    def _write_perf_gauge(self):
        path_str = self._perf_log_path
        if not path_str:
            return
        try:
            path = Path(path_str)
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and path.stat().st_size > 10 * 1024 * 1024:
                path.replace(path.with_suffix(path.suffix + '.1'))
            now_io = _read_proc_io()
            io_diff = {}
            if now_io and self._last_io:
                for key in ('rchar', 'wchar', 'write_bytes', 'cancelled_write_bytes', 'syscr', 'syscw'):
                    io_diff[key] = now_io.get(key, 0) - self._last_io.get(key, 0)
            self._last_io = now_io
            max_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss if resource is not None else None
            with self.lock:
                row = {
                    'at': round(time.time(), 2),
                    'maxRssRaw': max_rss,
                    'io': io_diff,
                    'blockedMs': round(self.lag_histogram['blockedMs'], 2),
                    'lockHold': {k: round(v, 2) if isinstance(v, float) else v for k, v in self.lock_hold.items()},
                    'gcGen2': {
                        'count': self._gc_count,
                        'totalMs': round(self._gc_total_ms, 2),
                        'maxMs': round(self._gc_max_ms, 2),
                    },
                    'bytes': dict(self.byte_counters),
                }
            with path.open('a', encoding='utf-8') as stream:
                stream.write(json.dumps(row, separators=(',', ':')) + '\n')
        except OSError:
            pass

    async def _heartbeat(self):
        interval = 0.05
        next_gauge = time.monotonic() + 1.0
        while True:
            started = time.monotonic()
            await asyncio.sleep(interval)
            now = time.monotonic()
            self.record_lag(max(0.0, now - started - interval))
            if self._perf_log_path and now >= next_gauge:
                next_gauge = now + 1.0
                self._write_perf_gauge()

    def start(self):
        if self._gc_callback is None:
            self._gc_callback = self._on_gc
            gc.callbacks.append(self._gc_callback)
        if self.task is None:
            self._last_io = _read_proc_io() if self._perf_log_path else None
            self.task = asyncio.create_task(self._heartbeat())

    async def close(self):
        if self._gc_callback is not None:
            try:
                gc.callbacks.remove(self._gc_callback)
            except ValueError:
                pass
            self._gc_callback = None
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    def snapshot(self):
        with self.lock:
            return {'schemaVersion': 1, 'startedAt': self.started,
                    'counters': dict(self.counters),
                    'byteCounters': dict(self.byte_counters),
                    'operations': {name: {key: round(value, 2) if key != 'count' else value
                                         for key, value in values.items()}
                                   for name, values in self.operations.items()},
                    'slowOperations': [dict(row) for row in self.slow],
                    'runtimeTimings': [{**row, 'marks': dict(row['marks'])} for row in self.runtime_timings],
                    'eventLoopDelays': [dict(row) for row in self.lag],
                    'eventLoopHistogram': {
                        'samples': self.lag_histogram['samples'],
                        'blockedMs': round(self.lag_histogram['blockedMs'], 2),
                        'buckets': dict(self.lag_histogram['buckets']),
                    },
                    'lockHold': {
                        'count': self.lock_hold['count'],
                        'totalMs': round(self.lock_hold['totalMs'], 2),
                        'maxMs': round(self.lock_hold['maxMs'], 2),
                    },
                    'gcPauses': {
                        'count': self._gc_count,
                        'totalMs': round(self._gc_total_ms, 2),
                        'maxMs': round(self._gc_max_ms, 2),
                    },
                    'historyProjectionFailures': [dict(row) for row in self.projection_failures],
                    'shellQueries': [{**row, **({'failure': dict(row['failure'])}
                                      if 'failure' in row else {})} for row in self.shell_queries],
                    'storageCollection': dict(self.storage_collection) if self.storage_collection is not None else None,
                    'shellResourceRebuilds': {'total': self.resource_rebuild_counts['total'],
                        'byReason': dict(self.resource_rebuild_counts['byReason']),
                        'byResource': dict(self.resource_rebuild_counts['byResource']),
                        'recent': [{**row, 'reasons': list(row['reasons']),
                                    'changedGlobals': list(row['changedGlobals'])}
                                   for row in self.resource_rebuilds]},
                    'limitations': ['Inclusive operations overlap; do not add their durations.',
                                    'Loop delays include host suspension and scheduling; they do not identify the cause.',
                                    'No request bodies, prompts, credentials, paths or stack locals are collected.']}


def measured(name, *, session=False):
    """Labels are call-site constants. Optional identity is an existing chat ID."""
    def decorate(function):
        asynchronous = inspect.iscoroutinefunction(function)
        def measurement(owner, args):
            service = getattr(owner, 'service', owner)
            diagnostics = getattr(service, 'performance_diagnostics', None)
            identity = args[0] if session and args else None
            if isinstance(identity, dict):
                identity = identity.get('id')
            return (diagnostics.measure(name, synchronous=not asynchronous, session_id=identity)
                    if diagnostics is not None else nullcontext())
        if asynchronous:
            @wraps(function)
            async def wrapped(self, *args, **kwargs):
                with measurement(self, args):
                    return await function(self, *args, **kwargs)
        else:
            @wraps(function)
            def wrapped(self, *args, **kwargs):
                with measurement(self, args):
                    return function(self, *args, **kwargs)
        return wrapped
    return decorate


def measure(service, name, **kwargs):
    diagnostics = getattr(service, 'performance_diagnostics', None)
    return diagnostics.measure(name, **kwargs) if diagnostics is not None else nullcontext()


def count(service, name, amount=1):
    diagnostics = getattr(service, 'performance_diagnostics', None)
    if diagnostics is not None:
        diagnostics.increment(name, amount)


def count_bytes(service, name, amount):
    diagnostics = getattr(service, 'performance_diagnostics', None)
    if diagnostics is not None:
        diagnostics.record_bytes(name, amount)


class TimedLock(asyncio.Lock):
    """Same cancellation/fairness behavior, with inclusive acquisition and hold latency."""
    def __init__(self, service, name):
        super().__init__()
        self.service, self.name = service, name
        self._acquired_at = None

    async def acquire(self):
        with measure(self.service, self.name):
            result = await super().acquire()
        self._acquired_at = time.monotonic()
        return result

    def release(self):
        acquired = self._acquired_at
        self._acquired_at = None
        try:
            super().release()
        finally:
            if acquired is not None:
                diagnostics = getattr(self.service, 'performance_diagnostics', None)
                if diagnostics is not None:
                    diagnostics.record_lock_hold((time.monotonic() - acquired) * 1000)
