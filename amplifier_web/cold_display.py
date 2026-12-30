"""Lazy, lossless display fields over the existing immutable resource store.

Session identities and workflow authority never leave hot state. Only named
payloads retire, after their exact bodies and references have committed. Reads
and mutations keep the existing dict interface; no runtime is mounted to reload.
"""
from collections import OrderedDict
import copy
import hashlib
import json
import sys
import time

from .resource_files import put
from .state_storage import resource

MARKER = '_coldFields'
SESSION_FIELDS = frozenset({'messages', 'execution', 'historyActivity', 'configuration'})
CONTROL_FIELDS = frozenset({'modelCatalogs', 'catalog.inspect', 'configuration.inspect'})
_CONTAINER_TYPES = frozenset({dict, list, tuple, set, frozenset})
_SCALAR_TYPES = frozenset({str, int, float, bool, type(None)})


def _measure_refcount_offsets() -> tuple[int, int]:
    """Measure CPython's exact local-call refcount baseline for this interpreter.

    CPython <=3.13 increments a local's refcount on call boundaries (+1);
    CPython 3.14+ passes borrowed references for local loads (+0). Measuring
    the exact call shapes directly avoids version-specific hardcoded offsets.
    """
    if sys.implementation.name != 'cpython':
        return 0, 0
    # 1. Graph node inside exclusively_owned(): 1 owning container edge + objects[id] + current + getrefcount(current).
    owner = {'v': {}}
    objects = {0: owner['v']}
    current = objects[0]
    graph_extra = sys.getrefcount(current) - 1
    del current, objects, owner
    # 2. Unaliased runtimeControl entry: map slot + local + getrefcount(local).
    controls = {'k': {}}
    control = controls.get('k')
    control_exact = sys.getrefcount(control)
    del control, controls
    return graph_extra, control_exact


_GRAPH_REFCOUNT_EXTRA, _CONTROL_REFCOUNT_EXACT = _measure_refcount_offsets()


def _json_str_bytes(value: str) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode('utf-8'))


def _json_key_bytes(key, *, strict_builtins: bool = False) -> int | None:
    kt = type(key)
    if kt is str:
        return _json_str_bytes(key)
    if key is None:
        return 6  # "null"
    if kt is bool:
        return 6 if key else 7  # "true" / "false"
    if kt is int:
        return len(str(key)) + 2
    if kt is float:
        return len(json.dumps(key)) + 2
    if strict_builtins:
        if kt is tuple or kt is frozenset:
            raise TypeError(f'keys must be str, int, float, bool or None, not {kt.__name__}')
        return None
    if isinstance(key, str):
        return _json_str_bytes(str.__str__(key))
    if isinstance(key, (int, float)):
        return len(json.dumps(key)) + 2
    raise TypeError(f'keys must be str, int, float, bool or None, not {kt.__name__}')


def json_bytes_at_least(value, threshold: int, *, separators=None, strict_builtins: bool = False) -> bool:
    """Return True as soon as the UTF-8 JSON encoding of ``value`` reaches ``threshold`` bytes.

    Purely iterative with integer-only cycle tracking so early returns never
    leave generator/closure references alive on ``value`` (critical for CPython
    ``exclusively_owned()`` refcount checks). When ``strict_builtins=True``,
    non-exact subclasses return ``False`` without invoking overridden methods.
    """
    if threshold <= 0:
        return True
    if separators is None:
        item_sep_len, key_sep_len = 2, 2  # ', ' and ': '
    else:
        item_sep_len = len(separators[0].encode('utf-8'))
        key_sep_len = len(separators[1].encode('utf-8'))

    _POP = object()
    total = 0
    active: set[int] = set()
    stack: list = [value]
    while stack:
        item = stack.pop()
        if item is _POP:
            active.discard(stack.pop())
            continue
        t = type(item)
        if t is str:
            if total + len(item) + 2 >= threshold:
                return True
            total += _json_str_bytes(item)
        elif item is None:
            total += 4
        elif t is bool:
            total += 4 if item else 5
        elif t is int:
            total += len(str(item))
        elif t is float:
            total += len(json.dumps(item))
        elif t is dict or (not strict_builtins and isinstance(item, dict)):
            oid = id(item)
            if oid in active:
                raise ValueError('Circular reference detected')
            n = len(item)
            total += 2
            if n:
                total += (n - 1) * item_sep_len + n * key_sep_len
                if total >= threshold:
                    return True
                active.add(oid)
                stack.append(oid)
                stack.append(_POP)
                for k, v in item.items():
                    kt = type(k)
                    if kt is str and total + len(k) + 2 >= threshold:
                        return True
                    kb = _json_key_bytes(k, strict_builtins=strict_builtins)
                    if kb is None:
                        return False
                    total += kb
                    if total >= threshold:
                        return True
                    stack.append(v)
        elif t is list or t is tuple or (not strict_builtins and isinstance(item, (list, tuple))):
            oid = id(item)
            if oid in active:
                raise ValueError('Circular reference detected')
            n = len(item)
            total += 2
            if n:
                total += (n - 1) * item_sep_len
                if total >= threshold:
                    return True
                active.add(oid)
                stack.append(oid)
                stack.append(_POP)
                stack.extend(reversed(item))
        elif strict_builtins:
            if t is set or t is frozenset:
                raise TypeError(f'Object of type {t.__name__} is not JSON serializable')
            return False
        elif isinstance(item, str):
            base = str.__str__(item)
            if total + len(base) + 2 >= threshold:
                return True
            total += _json_str_bytes(base)
        elif isinstance(item, (int, float)):
            total += len(json.dumps(item))
        else:
            raise TypeError(f'Object of type {t.__name__} is not JSON serializable')
        if total >= threshold:
            return True
    return False

def load(db, reference):
    if reference.get('executionProjection') in {2, 3}:
        from .execution_records import materialize
        return materialize(db, reference)
    if reference.get('workerProjection') == 1:
        from . import worker_store
        return worker_store.load_workers(db, reference)
    if reference.get('messageProjection') == 1:
        from . import message_store
        return message_store.load_messages(db, reference)
    value = resource(db, reference['$resource'])
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    if hashlib.sha256(encoded.encode()).hexdigest() != reference['$resource']:
        raise ValueError('The saved display payload changed. Its files were preserved.')
    return value


def raw(row):
    return dict(dict.items(row))

def detached(row):
    """Explicit read-only snapshot wrapper, not the mutable shallow-copy API."""
    if isinstance(row, ColdRecord):
        value = raw(row)
        value[MARKER] = copy.deepcopy(value.get(MARKER, {}))
        owner = getattr(row, '_working_execution', None)
        result = ColdRecord(value, row.db)
        if owner is not None:
            result._working_execution = owner.detached()
        exec_ref = value[MARKER].get('execution')
        if exec_ref and exec_ref.get('executionProjection') == 3 and 'execution' not in value:
            from . import execution_store
            try:
                existing_gen = getattr(row, '_sqlite_generation', None)
                gen = existing_gen if existing_gen is not None else execution_store.current_generation(row.db, exec_ref)
                result._sqlite_generation = gen
                if owner is not None:
                    result._working_execution._expected_generation = gen
            except ValueError:
                pass
        workers_ref = value[MARKER].get('workers')
        if workers_ref and workers_ref.get('workerProjection') == 1 and 'workers' not in value:
            from . import worker_store
            try:
                existing_wgen = getattr(row, '_sqlite_workers_generation', None)
                wgen = existing_wgen if existing_wgen is not None else worker_store.current_generation(row.db, workers_ref)
                result._sqlite_workers_generation = wgen
            except ValueError:
                pass
        messages_ref = value[MARKER].get('messages')
        if messages_ref and messages_ref.get('messageProjection') == 1 and 'messages' not in value:
            from . import message_store
            try:
                existing_mgen = getattr(row, '_sqlite_messages_generation', None)
                mgen = existing_mgen if existing_mgen is not None else message_store.current_generation(row.db, messages_ref)
                result._sqlite_messages_generation = mgen
            except ValueError:
                pass
        return result
    return dict(row)


def _graph(value):
    value_type = type(value)
    if value_type not in _CONTAINER_TYPES:
        return ({}, {}) if value_type in _SCALAR_TYPES else (None, None)
    objects = {}
    incoming = {id(value): 1}
    pending = [value]
    containers = _CONTAINER_TYPES
    scalars = _SCALAR_TYPES
    while pending:
        current = pending.pop()
        identity = id(current)
        if identity in objects:
            continue
        objects[identity] = current
        if type(current) is dict:
            for k, v in current.items():
                kt = type(k)
                if kt in containers:
                    kid = id(k)
                    incoming[kid] = incoming.get(kid, 0) + 1
                    pending.append(k)
                elif kt not in scalars:
                    return None, None  # unknown nested ownership stays resident
                vt = type(v)
                if vt in containers:
                    vid = id(v)
                    incoming[vid] = incoming.get(vid, 0) + 1
                    pending.append(v)
                elif vt not in scalars:
                    return None, None  # unknown nested ownership stays resident
        else:
            for child in current:
                ct = type(child)
                if ct in containers:
                    cid = id(child)
                    incoming[cid] = incoming.get(cid, 0) + 1
                    pending.append(child)
                elif ct not in scalars:
                    return None, None  # unknown nested ownership stays resident
    return objects, incoming


def exclusively_owned(row, key):
    """Conservatively retain a mutable graph while any issued alias exists.

    CPython reference counts include exactly the graph's incoming edges plus
    the object map, local variable and getrefcount argument at this boundary.
    Other runtimes/custom containers are retained rather than guessed safe.
    """
    if sys.implementation.name != 'cpython':
        return False
    value = dict.__getitem__(row, key)
    value_type = type(value)
    if value_type not in _CONTAINER_TYPES and value_type not in _SCALAR_TYPES:
        return False
    objects, incoming = _graph(value)
    del value
    if objects is None:
        return False
    for identity in objects:
        current = objects[identity]
        if sys.getrefcount(current) > incoming[identity] + _GRAPH_REFCOUNT_EXTRA:
            return False
    return True


def _load_workers(row, db, reference):
    from . import worker_store
    return worker_store.load_workers(
        db,
        reference,
        owner=dict.get(row, 'id') if isinstance(row, dict) else None,
        expected_generation=getattr(row, '_sqlite_workers_generation', None),
    )


def _load_messages(row, db, reference):
    from . import message_store
    return message_store.load_messages(
        db,
        reference,
        owner=dict.get(row, 'id') if isinstance(row, dict) else None,
        expected_generation=getattr(row, '_sqlite_messages_generation', None),
    )


def materialize(row, db):
    value = raw(row)
    references = value.pop(MARKER, {})
    for key, reference in references.items():
        if key not in value:
            if key == 'workers' and reference.get('workerProjection') == 1:
                value[key] = _load_workers(row, db, reference)
            elif key == 'messages' and reference.get('messageProjection') == 1:
                value[key] = _load_messages(row, db, reference)
            else:
                owner = getattr(row, '_working_execution', None) if key == 'execution' else None
                value[key] = owner.snapshot() if owner is not None else load(db, reference)
    return value


def cold_snapshot(row):
    """Deep-copy resident fields without hydrating cold references from disk.

    Returns a detached ``ColdRecord`` over any still-cold fields and preserves
    any active ``_working_execution`` overlay via ``owner.detached()`` so
    callers (like ``_send``, ``_retry_message``, and ``_notify_completion``)
    observe exact current turn state without materializing multi-megabyte cold
    execution/message blobs from disk. For mutable SQLite v3 executions,
    SQLite workers, and SQLite messages, freezes a detached copy at the snapshot
    boundary (honoring any attached generation fence) so later commits cannot
    alter an existing snapshot.
    """
    if not isinstance(row, ColdRecord):
        return copy.deepcopy(row)
    copied = copy.deepcopy(raw(row))
    owner = getattr(row, '_working_execution', None)
    exec_ref = copied.get(MARKER, {}).get('execution')
    workers_ref = copied.get(MARKER, {}).get('workers')
    messages_ref = copied.get(MARKER, {}).get('messages')
    if workers_ref and workers_ref.get('workerProjection') == 1 and 'workers' not in copied:
        copied['workers'] = _load_workers(row, row.db, workers_ref)
        copied[MARKER].pop('workers', None)
    if messages_ref and messages_ref.get('messageProjection') == 1 and 'messages' not in copied:
        copied['messages'] = _load_messages(row, row.db, messages_ref)
        copied[MARKER].pop('messages', None)
    if exec_ref and exec_ref.get('executionProjection') == 3 and 'execution' not in copied:
        copied['execution'] = owner.snapshot() if owner is not None else load(row.db, exec_ref)
        copied[MARKER].pop('execution', None)
        return ColdRecord(copied, row.db)
    result = ColdRecord(copied, row.db)
    if owner is not None:
        result._working_execution = owner.detached()
    return result


class ColdRecord(dict):
    """Resolve a named cold field before handing out its mutable value."""
    def __init__(self, value, db, touch=None):
        super().__init__(value)
        self.db, self.touch = db, touch

    def __contains__(self, key):
        return dict.__contains__(self, key) or key in dict.get(self, MARKER, {})

    def __getitem__(self, key):
        if not dict.__contains__(self, key):
            reference = dict.get(self, MARKER, {}).get(key)
            if reference is not None:
                # Do not replace newer metadata or hide an unreadable body.
                owner = getattr(self, '_working_execution', None) if key == 'execution' else None
                expected_gen = getattr(self, '_sqlite_generation', None) if key == 'execution' else None
                if expected_gen is not None and reference.get('executionProjection') == 3:
                    from . import execution_store
                    execution_store.selection_metadata(
                        self.db, reference, 'nodes',
                        budget=execution_store.ReadBudget(expected_generation=expected_gen),
                    )
                if key == 'workers' and reference.get('workerProjection') == 1:
                    value = _load_workers(self, self.db, reference)
                elif key == 'messages' and reference.get('messageProjection') == 1:
                    value = _load_messages(self, self.db, reference)
                else:
                    value = owner.expose() if owner is not None else load(self.db, reference)
                if owner is not None:
                    del self._working_execution
                if key == 'execution' and reference.get('executionProjection') == 3:
                    self._exposed_v3_ref = copy.deepcopy(reference)
                    if owner is None and type(value) is dict:
                        from .execution_preparation import build_sqlite_seed
                        seed = build_sqlite_seed(self, self.db, reference, value)
                        if seed is not None:
                            self._exposed_v3_seed = seed
                dict.__setitem__(self, key, value)
                # The returned list/dict is mutable. Once handed out it must be
                # saved from live memory, never from its older frozen reference.
                dict.get(self, MARKER, {}).pop(key, None)
                if key == 'messages':
                    # Once this mutable body escapes, borrowed aliases can
                    # change it without another setter. Retire its summaries.
                    dict.pop(self, '_coldMessageCount', None)
                    dict.pop(self, '_coldNotifications', None)
                if self.touch:
                    self.touch()
        return dict.__getitem__(self, key)

    def get(self, key, default=None):
        return self[key] if key in self else default

    def setdefault(self, key, default=None):
        if key not in self:
            self[key] = default
        return self[key]

    def __setitem__(self, key, value):
        if key == 'execution' and hasattr(self, '_working_execution'):
            del self._working_execution
        dict.__setitem__(self, key, value)
        if key == 'messages':
            dict.pop(self, '_coldMessageCount', None)
            dict.pop(self, '_coldNotifications', None)
        if key != MARKER:
            dict.get(self, MARKER, {}).pop(key, None)
            if self.touch and key in SESSION_FIELDS | CONTROL_FIELDS:
                self.touch()

    def __delitem__(self, key):
        if key == 'execution' and hasattr(self, '_working_execution'):
            del self._working_execution
        references = dict.get(self, MARKER, {})
        present = dict.__contains__(self, key)
        if key not in references and not present:
            raise KeyError(key)
        references.pop(key, None)
        if present:
            dict.__delitem__(self, key)
        if key == 'messages':
            dict.pop(self, '_coldMessageCount', None)
            dict.pop(self, '_coldNotifications', None)

    def pop(self, key, *default):
        if key not in self:
            if default:
                return default[0]
            raise KeyError(key)
        value = self[key]
        del self[key]
        return value

    def update(self, *args, **kwargs):
        for key, value in dict(*args, **kwargs).items():
            if key != MARKER:
                self[key] = value  # private references are never merge-patch data

    def __ior__(self, other):
        self.update(other)
        return self

    def __or__(self, other):
        return self.copy() | (other.copy() if isinstance(other, ColdRecord) else dict(other))

    def __ror__(self, other):
        return (other.copy() if isinstance(other, ColdRecord) else dict(other)) | self.copy()

    def popitem(self):
        # Ordinary mutable dict consumers must not pop the private manifest
        # while it still owns virtual fields.
        for key in tuple(dict.get(self, MARKER, {})):
            self[key]
        if not dict.get(self, MARKER):
            dict.pop(self, MARKER, None)
        return dict.popitem(self)

    def clear(self):
        if hasattr(self, '_working_execution'):
            del self._working_execution
        dict.clear(self)

    def __iter__(self):
        return iter(dict.fromkeys([*(key for key in dict.keys(self) if key != MARKER),
                                   *dict.get(self, MARKER, {})]))

    def keys(self):
        return dict.fromkeys(iter(self)).keys()

    def __len__(self):
        return len(self.keys())

    def items(self):
        for key in tuple(dict.get(self, MARKER, {})):
            self[key]
        # Internal frozen-reference maps are not ordinary mutable patch data.
        # Once resolved, no empty manifest may escape into another row's merge.
        dict.pop(self, MARKER, None)
        return dict.items(self)

    def __copy__(self):
        return dict(self.items())

    def __deepcopy__(self, memo):
        value = copy.deepcopy(materialize(self, self.db), memo)
        memo[id(self)] = value
        return value

    def copy(self):
        return dict(self.items())


def notifications(row):
    """Only the newest 100 per-session rows can reach global last-100 output."""
    if isinstance(row, ColdRecord) and not dict.__contains__(row, 'messages'):
        return row.get('_coldNotifications', [])
    result = [{**{key: message[key] for key in ('id', 'role', 'via', 'createdAt') if key in message},
             'sessionId': row['id'], 'text': message.get('text', '')[:500]}
            for message in row.get('messages', [])
            if message.get('role') == 'assistant' and message.get('via') == 'text']
    return sorted(result, key=lambda row: row.get('createdAt', 0))[-100:]


def message_count(row):
    if isinstance(row, ColdRecord) and not dict.__contains__(row, 'messages'):
        return row.get('_coldMessageCount', 0)
    return len(row.get('messages', []))


class ColdDisplay:
    RECENT_LIMIT = 8
    IDLE_SECONDS = 60
    MIN_BYTES = 16000
    RETIRE_BATCH = 4
    PROBE_BATCH = 64
    SLICE_SECONDS = 0.025

    def __init__(self, service):
        self.service = service
        self.recent = OrderedDict()
        self.last_sweep = 0
        self.persisting = False
        self.probe_cursor = 0

    def touch(self, identity):
        self.recent[identity] = time.monotonic()
        self.recent.move_to_end(identity)

    def record(self, value):
        identity = value['id']
        if not value.get('historyManaged') or value.get('historyLoaded'):
            self.touch(identity)
        record = ColdRecord(value, self.service.db)
        record.touch = lambda sid=identity: self.touch(sid)
        return record

    def track_restored(self):
        for row in self.service._state.get('sessions', []):
            if isinstance(row, ColdRecord):
                row.touch = lambda sid=row['id']: self.touch(sid)
                if any(dict.__contains__(row, key) for key in SESSION_FIELDS):
                    self.recent.setdefault(row['id'], 0)

    @staticmethod
    def is_cold(row):
        return any(key not in dict.keys(row) for key in dict.get(row, MARKER, {}))

    def hydrate(self, row):
        if isinstance(row, ColdRecord):
            for key in tuple(dict.get(row, MARKER, {})):
                row[key]
        self.touch(row['id'])
        control = self.service._state.get('runtimeControl', {}).get(row['id'])
        if isinstance(control, ColdRecord):
            for key in tuple(dict.get(control, MARKER, {})):
                control[key]
        return row

    def _cool(self, row, fields, *, deferred_sqlite=None, deferred_sqlite_messages=None):
        sized = []
        for key in fields:
            if not dict.__contains__(row, key):
                continue
            failed = False
            try:
                large = json_bytes_at_least(
                    dict.__getitem__(row, key), self.MIN_BYTES, strict_builtins=True,
                )
            except (TypeError, ValueError):
                failed = True
                large = False
            if failed:
                # Check ownership AFTER leaving the except block so no active
                # traceback frame holds an extra reference on row[key].
                if exclusively_owned(row, key):
                    json.dumps(dict.__getitem__(row, key), ensure_ascii=False).encode('utf-8')
                continue
            if large:
                sized.append(key)
        safe = {key for key in sized if exclusively_owned(row, key)}
        if not safe:
            return dict(dict.get(row, MARKER, {}))
        values = raw(row)
        references = dict(values.get(MARKER, {}))
        for key in fields:
            if key not in safe:
                continue
            value = values[key]
            if key == 'execution':
                from . import execution_store
                from .session_projection import stored_execution
                value = stored_execution(value)
                if execution_store.use_sqlite_execution() and deferred_sqlite is not None:
                    # Defer mutable SQLite v3 import until the atomic _save()
                    # transaction so a save failure or crash cannot orphan a
                    # pre-committed incarnation bump.
                    deferred_sqlite[row['id']] = (row, value)
                    continue
                reference = execution_reference(self.service.db, value)
            elif key == 'messages':
                from . import message_store
                if (message_store.use_sqlite_messages()
                        and deferred_sqlite_messages is not None
                        and isinstance(value, list)):
                    deferred_sqlite_messages[row['id']] = (row, value)
                    continue
                reference = put(self.service.db, value)
            else:
                reference = put(self.service.db, value)
            if key == 'messages':
                from .media_saved_aliases import binding_hint
                reference = binding_hint(row, reference, value)
            references[key] = reference
        return references

    def retire(self, *, force=False):
        service, now = self.service, time.monotonic()
        if self.persisting or getattr(service, '_progress_dirty', False):
            return set()
        if not force and now - self.last_sweep < 15:
            return set()
        self.last_sweep = now
        from .history_demand import subscribed_sessions
        protected = subscribed_sessions(service) | {service._state.get('voice', {}).get('sessionId')}
        rows = service._state.get('sessions', [])
        index = None
        if not force:
            index = service.projections.sessions(service._state)
            for sid in tuple(self.recent):
                if sid not in index.by_id:
                    self.recent.pop(sid, None)  # deleted/remapped records do not starve the queue
        selected = service._state.get('selectedSessionId')
        if not service.queue_clients:
            protected.add(selected)  # legacy foreground compatibility
        protected.update(list(self.recent)[-self.RECENT_LIMIT:] if self.RECENT_LIMIT else ())
        eligible = []
        if force:
            candidates = rows
        else:
            # The complete catalog starts unloaded. Only recently touched body
            # records need retirement; idle sweeps never walk 24k cold summaries.
            ids = [sid for sid in self.recent if sid not in protected]
            start = self.probe_cursor % len(ids) if ids else 0
            ordered = ids[start:] + ids[:start]
            ids = ordered[:self.PROBE_BATCH]
            candidates = [index.by_id[sid] for sid in ids if sid in index.by_id]
        began = time.monotonic()
        deferred_sqlite = {}
        deferred_sqlite_messages = {}
        try:
            for row in candidates:
                if not force:
                    self.probe_cursor += 1
                    if time.monotonic() - began >= self.SLICE_SECONDS:
                        break
                if (not isinstance(row, ColdRecord) or row['id'] in protected
                        or row.get('status') in {'working','running','starting','stopping','ready'}
                        or row.get('configurationBusy') or row.get('historyLoading')
                        or row.get('naming', {}).get('status') == 'working'
                        or any(a.get('status', 'pending') == 'pending' for a in row.get('approvals', []))
                        or (any(isinstance(w, dict) and isinstance(w.get('status'), str)
                                and w['status'] in {'working','running','starting','queued','pending','stopping'}
                                for w in dict.__getitem__(row, 'workers'))
                            if dict.__contains__(row, 'workers')
                            else dict.get(row, MARKER, {}).get('workers', {}).get('activeCount', 0) > 0)
                        or (not force and now - self.recent.get(row['id'], 0) < self.IDLE_SECONDS)):
                    continue
                control = service._state.get('runtimeControl', {}).get(row['id'])
                if control is not None and not isinstance(control, ColdRecord):
                    # Do not disconnect an issued alias to the authoritative control
                    # record. The map + this local + getrefcount are its only known
                    # references; other owners require keeping its exact identity.
                    if sys.implementation.name == 'cpython' and sys.getrefcount(control) == _CONTROL_REFCOUNT_EXACT:
                        control = ColdRecord(control, service.db, lambda sid=row['id']: self.touch(sid))
                        service._state['runtimeControl'][row['id']] = control
                    else:
                        control = None
                body_refs = self._cool(
                    row, SESSION_FIELDS,
                    deferred_sqlite=deferred_sqlite,
                    deferred_sqlite_messages=deferred_sqlite_messages,
                )
                control_refs = self._cool(control, CONTROL_FIELDS) if control is not None else {}
                if (body_refs != dict.get(row, MARKER, {}) or control_refs != dict.get(control or {}, MARKER, {})
                        or row['id'] in deferred_sqlite or row['id'] in deferred_sqlite_messages):
                    eligible.append((row, control, body_refs, control_refs))
                if not force and (len(eligible) >= self.RETIRE_BATCH
                                  or time.monotonic() - began >= self.SLICE_SECONDS):
                    break  # deadline checked between records, not inside a payload
        except BaseException:
            if service.db.in_transaction:
                service.db.rollback()
            raise
        if not eligible:
            return set()
        # Commit additive file-backed resource bodies before persisting manifests.
        # Mutable SQLite v3 executions are staged below in the SAME transaction as
        # service._save() so a save failure or crash can never orphan an incarnation.
        if service.db.in_transaction:
            service.db.commit()
        for row, control, body_refs, control_refs in eligible:
            # Rollback restores earlier cold manifests, including fields that
            # have no resident value; it must never throw those references away.
            row._previous_cold_refs = copy.deepcopy(dict.get(row, MARKER, {}))
            if control is not None:
                control._previous_cold_refs = copy.deepcopy(dict.get(control, MARKER, {}))
            row['_coldMessageCount'] = message_count(row)
            row['_coldNotifications'] = notifications(row)
            row[MARKER] = body_refs
            if control is not None:
                control[MARKER] = control_refs
        changed = {row['id'] for row, *_ in eligible}
        self.persisting = True
        try:
            if deferred_sqlite:
                from . import execution_store
                if not service.db.in_transaction:
                    service.db.execute('BEGIN IMMEDIATE')
                for sid, (row, stored_tree) in deferred_sqlite.items():
                    prev_ref = getattr(row, '_exposed_v3_ref', None)
                    existing_v3 = (
                        prev_ref
                        if execution_store.is_sqlite_reference(prev_ref)
                        and prev_ref.get('$sqliteExecution') == sid
                        else None
                    )
                    service.db.execute('SAVEPOINT exec_retire')
                    try:
                        if existing_v3 is not None:
                            ref = execution_store.sync_tree(
                                service.db, (sid,), stored_tree, existing_ref=existing_v3,
                            )
                        else:
                            ref = execution_store.import_tree(service.db, (sid,), stored_tree)
                        service.db.execute('RELEASE SAVEPOINT exec_retire')
                    except ValueError:
                        service.db.execute('ROLLBACK TO SAVEPOINT exec_retire')
                        service.db.execute('RELEASE SAVEPOINT exec_retire')
                        ref = execution_reference(service.db, stored_tree)
                    except BaseException:
                        service.db.execute('ROLLBACK TO SAVEPOINT exec_retire')
                        service.db.execute('RELEASE SAVEPOINT exec_retire')
                        raise
                    row[MARKER]['execution'] = ref
            if deferred_sqlite_messages:
                from . import message_store
                from .media_saved_aliases import binding_hint
                if not service.db.in_transaction:
                    service.db.execute('BEGIN IMMEDIATE')
                for sid, (row, messages) in deferred_sqlite_messages.items():
                    service.db.execute('SAVEPOINT msg_retire')
                    try:
                        ref = message_store.sync_messages(service.db, sid, messages)
                        service.db.execute('RELEASE SAVEPOINT msg_retire')
                    except (ValueError, TypeError):
                        service.db.execute('ROLLBACK TO SAVEPOINT msg_retire')
                        service.db.execute('RELEASE SAVEPOINT msg_retire')
                        ref = put(service.db, messages)
                    row[MARKER]['messages'] = binding_hint(row, ref, messages)
            # Persist references while values still exist; persistence explicitly
            # prefers committed refs. Failure rolls back any staged SQLite v3 import
            # and must not evict resident bodies.
            service._save(session_ids=changed, record_only=True)
        except BaseException:
            if service.db.in_transaction:
                service.db.rollback()
            for row, control, *_ in eligible:
                row[MARKER] = row._previous_cold_refs
                if control is not None:
                    control[MARKER] = control._previous_cold_refs
            raise
        finally:
            self.persisting = False
        for row, control, body_refs, control_refs in eligible:
            for record, references in ((row, body_refs), (control, control_refs)):
                if record is not None:
                    for key in references:
                        dict.pop(record, key, None)
            if 'execution' in body_refs:
                for attr in ('_exposed_v3_ref', '_exposed_v3_seed'):
                    if hasattr(row, attr):
                        delattr(row, attr)
            from .session_projection import view_path
            service._view_cache.pop(str(view_path(service.data_dir, row)), None)
            service.projections.detail_bodies.pop(row['id'], None)
            event = getattr(service, 'event_log_view', None)
            if event:
                event.invalidate({row['id']})
                event.projected.pop(row['id'], None)
                event.read_paths.pop(row['id'], None)
                event.read_revisions.pop(row['id'], None)
            self.recent.pop(row['id'], None)
        service._browser_snapshot = None
        service._advance_client_snapshots(changed, True, service._state['revision'])
        return changed


def saved(row):
    """Cold-aware storage form: hot authority plus exact committed references."""
    value = raw(row)
    if MARKER in value:
        value[MARKER] = copy.deepcopy(value[MARKER])
    for key in value.get(MARKER, {}):
        value.pop(key, None)
    return value


def compact_execution_references(state, db):
    """Upgrade old cold trees once, before the host accepts connections.

    Only derived display rows are omitted, using the same policy as ordinary
    session saves. Old immutable bodies stay intact until the owning manifest
    commits and normal reachability collection proves them unreferenced.
    Process one payload at a time; never hydrate it into a resident session.
    """
    from .session_projection import stored_execution
    converted = {}
    for row in state.get('sessions', []):
        references = dict.get(row, MARKER, {})
        reference = references.get('execution')
        if not reference or reference.get('executionProjection') in {1, 2, 3}:
            continue
        identity = reference['$resource']
        if identity not in converted:
            value = stored_execution(load(db, reference))
            converted[identity] = execution_reference(db, value)
        references['execution'] = dict(converted[identity])


def pending_execution_nodes(rows):
    """Small facts computed from canonical rows, including encoded fragments."""
    from .capacity import LIVE
    from .execution import LIVE_PHASES, pending_voice_node
    observation = voice = False
    for row in rows:
        observation |= bool(
            (row.get('kind') == 'worker' and row.get('phase') in LIVE_PHASES)
            or (row.get('kind') == 'llm' and row.get('producerId') and row.get('phase') in LIVE)
        )
        voice |= bool(pending_voice_node(row))
        if observation and voice:
            break
    return observation, voice


def execution_reference(db, value, *, prepared=None, resource=None, node_summary=(False, False)):
    from itertools import chain
    from .execution import LIVE_PHASES
    pending, voice = pending_execution_nodes(chain(value.get('nodes', []), value.get('retiredUsageNodes', [])))
    pending_work = any(row.get('phase') in LIVE_PHASES for row in value.get('turns', []))
    voice |= any(turn.get('lifecycle') == 'voice' and turn.get('phase') in LIVE_PHASES
                 for turn in value.get('turns', []))
    from .resource_files import put_prepared
    reference = resource if resource is not None else (
        put(db, value) if prepared is None else put_prepared(db, prepared))
    return {**reference, 'executionProjection': 1, 'pendingObservation': pending or node_summary[0],
            'pendingWork': pending_work, 'pendingVoice': voice or node_summary[1]}
