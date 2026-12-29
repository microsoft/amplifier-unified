"""Disposable, content-checked canonical encoding of execution fragments.

Private pickle witnesses are hashed, NEVER unpickled, stored or accepted from
another source. Custom reducers are rejected before invocation. JSON and its
content hash remain the existing storage format and authority.
"""
from collections import OrderedDict
import copy
from dataclasses import dataclass, replace
import hashlib
import json
import io
import math
import pickle
import sys

from .resource_files import Prepared, prepare


class Unsupported(Exception):
    pass


@dataclass(frozen=True)
class ReferenceEntry:
    owner: tuple
    signature: tuple
    resource: object
    charge: int
    input_digest: bytes | None = None
    retired_digest: bytes | None = None
    projection: tuple | None = None
    input_charge: int = 0


@dataclass(frozen=True)
class _SqliteDigestParts:
    digest: bytes
    retired_digest: bytes | None
    node_chunk_digests: tuple[bytes, ...]
    retired_chunk_digests: tuple[bytes, ...]
    turns_digest: bytes | None
    fields_digest: bytes | None


@dataclass(frozen=True)
class _SqliteChunkState:
    node_chunk_digests: tuple[bytes, ...]
    node_chunk_ids: tuple[tuple[str, ...], ...]
    node_chunk_live_keys: tuple[frozenset[tuple], ...]
    retired_digest: bytes | None
    retired_chunk_digests: tuple[bytes, ...]
    retired_chunk_ids: tuple[tuple[str, ...], ...]
    turns_digest: bytes | None
    fields_digest: bytes | None
    turn_ids: frozenset[str]
    live_node_receipt_keys: frozenset[tuple]
    canonical_retired: bool


@dataclass(frozen=True)
class SqliteExecutionEntry:
    owner: tuple
    input_digest: bytes | None
    reference: dict
    generation: int
    lossless: bool = False
    promotable: bool = False
    tree_keys: frozenset[str] = frozenset()
    exclusive_failed_tree_id: int | None = None
    exclusive_failed_saves: int = 0
    chunk_state: _SqliteChunkState | None = None
    charge: int = 256


_EXCLUSIVE_RETRY_INTERVAL = 16


def _is_promotable_live_tree(tree: dict, value: dict) -> bool:
    """True when promoting an exclusively-owned plain tree into SQLite v3 + WorkingExecution
    preserves every active row, every non-liveObservation row, every accounting contribution,
    and every non-canonical retiredUsageNodes row losslessly.
    """
    from . import execution_records as records
    from .execution_usage_prefix import Rebuild, preserves_contribution
    from .session_projection import accounting_projection

    raw_nodes = tree.get('nodes', ())
    stored_nodes = value.get('nodes', ())
    raw_turns = tree.get('turns', ())
    stored_turns = value.get('turns', ())
    if (
        type(raw_nodes) is not list
        or type(stored_nodes) is not list
        or type(raw_turns) is not list
        or type(stored_turns) is not list
    ):
        return False
    for key, item in tree.items():
        if key in {'nodes', 'turns', 'retiredUsageNodes', 'plan'}:
            continue
        if key not in value or value[key] != item:
            return False
    for key in value:
        if key in {'nodes', 'turns', 'retiredUsageNodes', 'plan'}:
            continue
        if key not in tree:
            return False
    seen_turns: set[str] = set()
    for raw_turn, stored_turn in zip(raw_turns, stored_turns):
        if raw_turn != stored_turn:
            return False
        if raw_turn.get('canonicalHistory') or raw_turn.get('nativeHistory'):
            return False
        try:
            tkey = records.key('turns', raw_turn)
        except (ValueError, AttributeError):
            return False
        if tkey in seen_turns:
            return False
        seen_turns.add(tkey)
    seen_nodes: set[str] = set()
    live_accounting_keys: set[str] = set()
    for raw_node, stored_node in zip(raw_nodes, stored_nodes):
        if not isinstance(raw_node, dict):
            return False
        try:
            nkey = records.key('nodes', raw_node)
            skey = records.key('nodes', stored_node)
        except (ValueError, AttributeError):
            return False
        if nkey != skey or nkey in seen_nodes:
            return False
        seen_nodes.add(nkey)
        if raw_node != stored_node:
            if raw_node.get('liveObservation') is not True:
                return False
            # Verify both active and settled live-observed rows preserve exact
            # accounting contributions through storage so settling after promotion
            # cannot drop accounting-relevant fields.
            try:
                if not preserves_contribution(raw_node, stored_node):
                    return False
            except Rebuild:
                return False
        if raw_node.get('liveObservation') is True and raw_node.get('kind') in {'llm', 'worker'}:
            try:
                live_accounting_keys.add(records.key('retiredUsageNodes', raw_node))
            except (ValueError, AttributeError):
                return False
    stored_retired = value.get('retiredUsageNodes', ())
    if type(stored_retired) is not list:
        return False
    stored_retired_by_key: dict[str, dict] = {}
    for row in stored_retired:
        try:
            rkey = records.key('retiredUsageNodes', row)
        except (ValueError, AttributeError):
            return False
        if rkey in stored_retired_by_key:
            return False
        stored_retired_by_key[rkey] = row
    if 'retiredUsageNodes' in tree:
        raw_retired = tree['retiredUsageNodes']
        if type(raw_retired) is not list:
            return False
        seen_raw_retired: set[str] = set()
        for row in raw_retired:
            try:
                rkey = records.key('retiredUsageNodes', row)
            except (ValueError, AttributeError):
                return False
            if rkey in seen_raw_retired or rkey not in stored_retired_by_key:
                return False
            seen_raw_retired.add(rkey)
            if row != stored_retired_by_key[rkey]:
                # Only allow a prior retired receipt to change when it is already a
                # canonical accounting receipt (no custom fields) superseded by a
                # matching liveObservation llm/worker node.
                if rkey not in live_accounting_keys:
                    return False
                canonical = accounting_projection({'retiredUsageNodes': [row], 'nodes': []})
                if canonical != [row]:
                    return False
    return True


@dataclass(frozen=True)
class PendingSqliteExecution:
    sqlite_entry: SqliteExecutionEntry
    raw_tree_id: int
    can_cool: bool = False
    should_promote: bool = False
    reused: bool = False


def _sqlite_digest_parts(tree) -> _SqliteDigestParts | None:
    """Single-pass builtin-only digest split by 128-row chunks for incremental SQLite v3 sync."""
    if type(tree) is not dict or any(type(key) is not str or len(key) > 200 for key in tree):
        return None
    chunk = ExecutionPreparation.CHUNK
    overall = hashlib.sha256()
    fields_h = hashlib.sha256()
    turns_digest = None
    retired_digest = None
    node_chunks: list[bytes] = []
    retired_chunks: list[bytes] = []
    try:
        for name in sorted(tree):
            if name == 'plan':
                continue
            value = tree[name]
            is_chunked_list = type(value) is list and name in ('nodes', 'retiredUsageNodes')
            tag = _witness((name, is_chunked_list))
            overall.update(len(tag).to_bytes(8, 'big'))
            overall.update(tag)
            if is_chunked_list:
                r_all = hashlib.sha256() if name == 'retiredUsageNodes' else None
                for start in range(0, len(value), chunk):
                    w = _witness(value[start:start + chunk])
                    d = hashlib.sha256(w).digest()
                    overall.update(b'\x01' + len(w).to_bytes(8, 'big') + d)
                    if name == 'nodes':
                        node_chunks.append(d)
                    else:
                        retired_chunks.append(d)
                        r_all.update(len(w).to_bytes(8, 'big') + d)
                if r_all is not None:
                    retired_digest = r_all.digest()
            else:
                w = _witness(value)
                d = hashlib.sha256(w).digest()
                overall.update(b'\x00' + len(w).to_bytes(8, 'big') + d)
                if name == 'turns':
                    turns_digest = d
                elif name == 'retiredUsageNodes':
                    retired_digest = d
                elif name != 'nodes':
                    fields_h.update(len(tag).to_bytes(8, 'big') + tag + d)
    except (Unsupported, pickle.PicklingError, RecursionError, TypeError, ValueError):
        return None
    return _SqliteDigestParts(
        digest=overall.digest(),
        retired_digest=retired_digest,
        node_chunk_digests=tuple(node_chunks),
        retired_chunk_digests=tuple(retired_chunks),
        turns_digest=turns_digest,
        fields_digest=fields_h.digest(),
    )


def _build_sqlite_chunk_state(raw_tree: dict, stored_tree: dict, parts: _SqliteDigestParts) -> _SqliteChunkState | None:
    """Build per-chunk identity metadata linking raw 128-row slices to stored SQLite v3 keys."""
    from . import execution_store
    chunk = ExecutionPreparation.CHUNK
    raw_nodes = raw_tree.get('nodes')
    stored_nodes = stored_tree.get('nodes', [])
    if type(raw_nodes) is not list:
        return None
    try:
        # Map each stored node identity and per-chunk live receipt keys for 128-row slices.
        # Require unique string raw node IDs so raw-to-stored chunk attribution is strictly 1-to-1.
        node_chunk_ids: list[tuple[str, ...]] = []
        node_chunk_live_keys: list[frozenset[tuple]] = []
        seen_raw_ids: set[str] = set()
        stored_idx = 0
        for start in range(0, len(raw_nodes), chunk):
            raw_slice = raw_nodes[start:start + chunk]
            ids_in_chunk: list[str] = []
            live_in_chunk: set[tuple] = set()
            for r in raw_slice:
                if not isinstance(r, dict):
                    return None
                rid = r.get('id')
                if not isinstance(rid, str) or rid in seen_raw_ids:
                    return None
                seen_raw_ids.add(rid)
                if (
                    r.get('liveObservation')
                    and r.get('kind') in ('llm', 'worker')
                    and not r.get('nativeHistory')
                ):
                    live_in_chunk.add((r.get('sessionId'), rid))
                if stored_idx < len(stored_nodes):
                    srow = stored_nodes[stored_idx]
                    if srow.get('id') == rid:
                        ids_in_chunk.append(execution_store._key('nodes', srow))
                        stored_idx += 1
            node_chunk_ids.append(tuple(ids_in_chunk))
            node_chunk_live_keys.append(frozenset(live_in_chunk))
        if stored_idx != len(stored_nodes):
            return None

        raw_retired = raw_tree.get('retiredUsageNodes')
        stored_retired = stored_tree.get('retiredUsageNodes', [])
        canonical_retired = (
            type(raw_retired) is list
            and len(raw_retired) == len(stored_retired)
            and raw_retired == stored_retired
        )
        retired_chunk_ids: list[tuple[str, ...]] = []
        if canonical_retired:
            for start in range(0, len(stored_retired), chunk):
                retired_chunk_ids.append(
                    tuple(execution_store._key('retiredUsageNodes', r) for r in stored_retired[start:start + chunk])
                )

        live_node_receipt_keys = frozenset().union(*node_chunk_live_keys) if node_chunk_live_keys else frozenset()
        turn_ids = frozenset(
            t['id'] for t in stored_tree.get('turns', []) if isinstance(t, dict) and isinstance(t.get('id'), str)
        )
    except (ValueError, KeyError, TypeError):
        return None
    return _SqliteChunkState(
        node_chunk_digests=parts.node_chunk_digests,
        node_chunk_ids=tuple(node_chunk_ids),
        node_chunk_live_keys=tuple(node_chunk_live_keys),
        retired_digest=parts.retired_digest,
        retired_chunk_digests=parts.retired_chunk_digests,
        retired_chunk_ids=tuple(retired_chunk_ids),
        turns_digest=parts.turns_digest,
        fields_digest=parts.fields_digest,
        turn_ids=turn_ids,
        live_node_receipt_keys=live_node_receipt_keys,
        canonical_retired=canonical_retired,
    )


def build_sqlite_seed(session, db, reference: dict, value: dict) -> tuple | None:
    """Seed an unchanged-tree digest right when ColdRecord hydrates from SQLite v3."""
    from . import execution_store
    identity = dict.get(session, 'id')
    if not isinstance(identity, str) or not identity:
        return None
    owner = (id(session), dict.get(session, 'runtimeSessionId'), dict.get(session, 'workspace'))
    if not all(type(item) in (str, type(None)) for item in owner[1:]):
        return None
    parts = _sqlite_digest_parts(value)
    if parts is None:
        return None
    try:
        gen = execution_store.current_generation(db, reference, owner=(identity,))
        fresh_ref = execution_store.current_reference(db, reference, owner=(identity,))
    except ValueError:
        return None
    entry = SqliteExecutionEntry(
        owner=owner,
        input_digest=parts.digest,
        reference=fresh_ref,
        generation=gen,
        lossless=True,
        tree_keys=frozenset(value.keys()),
        chunk_state=None,
    )
    return (id(value), entry)


class _BoundedBytes(io.BytesIO):
    LIMIT = 8 * 1024 * 1024
    pickler = None

    def write(self, value):
        if (self.tell() + len(value) > self.LIMIT
                or self.pickler is not None and self.pickler.__sizeof__() > self.LIMIT * 4):
            raise Unsupported
        return super().write(value)


class _BuiltinsOnly(pickle.Pickler):
    # The C pickler handles exact builtins directly; every custom type reaches
    # this hook before __reduce__, __getstate__ or a buffer method can run.
    def reducer_override(self, value):
        raise Unsupported


def _witness(value, *, _size=False):
    if sys.implementation.name != 'cpython':
        raise Unsupported
    output = _BoundedBytes()
    output.pickler = _BuiltinsOnly(output, protocol=4)
    try:
        output.pickler.dump(value)
        encoded = output.getvalue()
        return (encoded, output.pickler.__sizeof__()) if _size else encoded
    finally:
        output.pickler = None  # Do not leave the writer/pickler cycle for GC.


def _input_digest(tree):
    """Private content comparison only; JSON remains the durable authority.

    Bound temporary witnesses by the existing chunk size. A digest retains no
    borrowed source graph or history bytes, and unsupported values keep the
    original projection/encoder path without calling their reduction hooks.
    """
    if (type(tree) is not dict or any(type(key) is not str or len(key) > 200 for key in tree)):
        return None
    digest = hashlib.sha256()
    retired = None
    node_digests, node_charge = [], 0
    def include(value, field_digest=None, *, node=False):
        nonlocal node_digests, node_charge
        if node and node_digests is not None:
            witness, memo = _witness(value, _size=True)
        else:
            witness = _witness(value)
        length = len(witness).to_bytes(8, 'big')
        node_digest = hashlib.sha256(witness).digest() if node else None
        digest.update(b'\x01' if node else b'\x00')
        digest.update(length)
        digest.update(node_digest if node else witness)
        if field_digest is not None:
            field_digest.update(length)
            field_digest.update(witness)
        if node and node_digests is not None:
            part = (node_digest, len(witness), memo)
            node_charge += sys.getsizeof(part) + sum(sys.getsizeof(item) for item in part)
            node_digests.append(part)
            if node_charge + sys.getsizeof(node_digests) > _BoundedBytes.LIMIT:
                node_digests = None
    try:
        for name in sorted(tree):
            if name == 'plan':
                continue  # stored_execution deliberately excludes native plans.
            value = tree[name]
            chunked = type(value) is list and len(value) >= ExecutionPreparation.CHUNK
            include((name, chunked))
            field_digest = hashlib.sha256() if name == 'retiredUsageNodes' and chunked else None
            if chunked:
                for start in range(0, len(value), ExecutionPreparation.CHUNK):
                    include(value[start:start + ExecutionPreparation.CHUNK], field_digest, node=name == 'nodes')
            else:
                include(value)
            if field_digest is not None:
                retired = field_digest.digest()
    except (Unsupported, pickle.PicklingError, RecursionError, TypeError, ValueError):
        return None
    # These digests leave only after the complete builtin witness succeeds.
    # They are borrowed by this save's placement pass, never retained in cache.
    return digest.digest(), retired, node_digests


def _canonical_retired(rows):
    """Borrow already canonical rows for one synchronous, builtin-only save.

    Called only after the complete input witness excludes custom hooks. Nothing
    here is retained or returned as an inline projection; ordinary callers keep
    detached accounting. Rows needing filtering or ordered reduction fall back.
    """
    from .session_projection import ACCOUNTING_FIELDS, is_accounting_usage_value
    if len(rows) < ExecutionPreparation.CHUNK:
        return None
    identities = set()
    for row in rows:
        if (type(row) is not dict or row.keys() - ACCOUNTING_FIELDS
                or row.get('kind') not in ('llm', 'worker')
                or type(row.get('id')) is not str or not row['id']
                or row.get('sessionId') is not None and type(row['sessionId']) is not str
                or type(row.get('revision', 0)) is not int):
            return None
        if 'usage' in row:
            usage = row['usage']
            if (type(usage) is not dict
                    or not all(is_accounting_usage_value(name, amount) for name, amount in usage.items())):
                return None
        identity = (row.get('sessionId'), row['id'])
        if identity in identities:
            return None
        identities.add(identity)
    return rows


class ExecutionPreparation:
    CHUNK = 128
    # At most 128 MiB retained across encoding, accounting and references.
    # Accounting and reference metadata each remain capped at 64 MiB; encoding
    # can use the remaining space instead of thrashing at a separate 64 MiB cap.
    MAX_BYTES = 64 * 1024 * 1024

    def __init__(self):
        self.entries = OrderedDict()
        self.bytes = 0
        self.admission_bytes = 0
        self.accounting = OrderedDict()
        self.accounting_bytes = 0
        self.references = OrderedDict()

    def _reserved(self, pending):
        entries = {id(entry): entry for entry in self.references.values()}
        entries.update((id(entry), entry) for entry in pending.values() if isinstance(entry, ReferenceEntry))
        return sum(entry.charge for entry in entries.values())

    def retired(self, owner, rows, reserved=None):
        """Private persistence-only projection from compact detached fragments.

        Content is witnessed on every use, including edits through borrowed
        aliases. These detached derived rows carry no storage/commit authority.
        They exist only while this service prepares its synchronous JSON save.
        """
        from .session_projection import accounting_projection
        if (type(owner) is not str or len(owner) > 200
                or type(rows) is not list or len(rows) < self.CHUNK):
            return None  # Keep the original projection and key/hook behavior.
        try:
            parts, witness_bytes = [], 0
            for start in range(0, len(rows), self.CHUNK):
                part = _witness(rows[start:start + self.CHUNK])
                witness_bytes += len(part)
                if witness_bytes > _BoundedBytes.LIMIT:
                    return None  # Do not expand the prior whole-witness budget.
                parts.append(hashlib.sha256(part).digest())
            witness = tuple(parts)
        except (Unsupported, pickle.PicklingError, RecursionError, TypeError, ValueError):
            return None
        old = self.accounting.get(owner)
        if old is not None and old[0] == witness:
            # This exact builtin content already passed the eligibility checks
            # below. Witnessing still rejects custom values and nested edits.
            self.accounting.move_to_end(owner)
            self._trim_encoding(self._reserved({}) if reserved is None else reserved)
            return [row for text, _ in old[1] for row in json.loads(text)]
        # Witness first: custom keys/values must not gain extra lookup hooks.
        if any(type(row) is not dict or type(row.get('id')) is not str
               or row.get('sessionId') is not None and type(row['sessionId']) is not str
               or type(row.get('revision', 0)) is not int for row in rows):
            return None
        # Revision/assignment precedence can cross fragments. Only independent
        # identities may be projected separately; duplicate input keeps the
        # original ordered reduction over the entire snapshot.
        if len({(row.get('sessionId'), row['id']) for row in rows}) != len(rows):
            return None
        result, fragments = [], []
        charge = sys.getsizeof(witness) + sys.getsizeof(owner) + 512
        for index, content in enumerate(witness):
            previous = old[1][index] if old is not None and index < len(old[1]) else None
            if previous is not None and old[0][index] == content:
                text, size = previous
                fragment = json.loads(text)
            else:
                fragment = accounting_projection({'retiredUsageNodes':
                    rows[index * self.CHUNK:(index + 1) * self.CHUNK]})
                if self._accounting_charge(fragment) > self.MAX_BYTES:
                    return None  # Preserve non-JSON Python values on the canonical path.
                try:
                    # Keep insertion order here: live accounting still merges
                    # these rows before the final canonical sorted encoding.
                    text = json.dumps(fragment, ensure_ascii=False, separators=(',', ':'))
                except (TypeError, ValueError, OverflowError, RecursionError):
                    return None
                size = sys.getsizeof(text)
                # Cold and reused fragments must have the same detached form:
                # source aliasing is not part of the accounting value, but can
                # otherwise invalidate downstream placement/encoding witnesses.
                fragment = json.loads(text)
            fragments.append((text, size))
            result.extend(fragment)
            charge += sys.getsizeof(content) + sys.getsizeof(fragments[-1]) + sys.getsizeof(size) + size
        # Only text and bounded digests survive this save, not the decoded graph.
        # A changed chunk never requires walking unchanged derived graphs.
        charge += sys.getsizeof(fragments)
        if old is not None:
            self.accounting_bytes -= self.accounting.pop(owner)[2]
        if charge <= self.MAX_BYTES:
            while self.accounting and self.accounting_bytes + charge > self.MAX_BYTES:
                self.accounting_bytes -= self.accounting.popitem(last=False)[1][2]
            self.accounting[owner] = (witness, fragments, charge)
            self.accounting_bytes += charge
        self._trim_encoding(self._reserved({}) if reserved is None else reserved)
        return result

    def _trim_encoding(self, reserved):
        while self.entries and self.bytes + self.accounting_bytes + reserved > 2 * self.MAX_BYTES:
            self.bytes -= self.entries.popitem(last=False)[1][2]

    def _accounting_charge(self, result):
        """Conservative detached-fragment size; unsupported containers stay uncached."""
        pending, seen, charge = [result], set(), 0
        while pending and charge <= self.MAX_BYTES:
            value = pending.pop()
            if id(value) in seen:
                continue
            seen.add(id(value))
            charge += sys.getsizeof(value)
            if type(value) is dict:
                if any(type(key) is not str for key in value):
                    return self.MAX_BYTES + 1  # JSON would change these keys.
                pending.extend(value.keys())
                pending.extend(value.values())
            elif type(value) is list:
                pending.extend(value)
            elif type(value) is float and not math.isfinite(value):
                return self.MAX_BYTES + 1
            elif type(value) not in (str, int, float, bool, type(None)):
                return self.MAX_BYTES + 1
        return charge

    def _part(self, key, value, reserved=0, project=None, summarize=None, *, witness=None):
        try:
            if witness is None:
                witness = hashlib.sha256(_witness(value)).digest()
        except (Unsupported, pickle.PicklingError, RecursionError, TypeError, ValueError):
            projected = project(value) if project else value
            return (json.dumps(projected, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode(),
                    None, summarize(projected) if summarize else None)
        old = self.entries.get(key)
        if old is not None and old[0] == witness:
            self.entries.move_to_end(key)
            return old[1], old[3], old[4]
        # Synchronous builtin traversal: no await or custom hook can mutate
        # the graph between witnessing it and applying the original encoder.
        projected = project(value) if project else value
        summary = summarize(projected) if summarize else None
        encoded = json.dumps(projected,
                             ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        token = object()
        charge = sys.getsizeof(witness) + sys.getsizeof(encoded) + sys.getsizeof(key) + sys.getsizeof(summary) + 256
        if old is not None:
            self.bytes -= self.entries.pop(key)[2]
        if charge + reserved + self.accounting_bytes <= 2 * self.MAX_BYTES:
            while self.entries and self.bytes + charge + reserved + self.accounting_bytes > 2 * self.MAX_BYTES:
                self.bytes -= self.entries.popitem(last=False)[1][2]
            self.entries[key] = (witness, encoded, charge, token, summary)
            self.bytes += charge
            # Most new fragments enter at the eviction end, protecting reuse
            # from large one-pass scans. Once a cache's worth of new bytes has
            # arrived, give one fragment normal recency so a later working set
            # can displace an idle one. Only this byte counter is retained.
            if old is None:
                self.admission_bytes += charge
                if self.admission_bytes >= 2 * self.MAX_BYTES - reserved - self.accounting_bytes:
                    self.admission_bytes = 0
                else:
                    self.entries.move_to_end(key, last=False)
            return encoded, token, summary
        return encoded, None, summary

    def placements(self, owner, rows, turns, receipts, reserved, *, node_digests=None):
        """Reuse canonical JSON, within the existing encoding budget.

        Called only after the whole input passes the builtin content witness.
        A fragment also witnesses every receipt and turn membership it depends
        on. Pending facts accompany that encoding, so unchanged fragments do
        not need decoding. No borrowed graph or new authority is retained.
        """
        from .cold_display import pending_execution_nodes
        from .session_projection import _stored_nodes
        if (type(rows) is not list or len(rows) < self.CHUNK
                or any(type(row) is not dict or any(
                    type(row.get(key)) not in (str, type(None))
                    for key in ('id', 'sessionId', 'turnId', 'kind')) for row in rows)):
            return None
        parts, observation, voice = [], False, False
        for start in range(0, len(rows), self.CHUNK):
            fragment = rows[start:start + self.CHUNK]
            dependencies = [(row.get('turnId') in turns,
                receipts.get((row.get('sessionId'), row.get('id')))
                if row.get('kind') in ('llm', 'worker') else None) for row in fragment]
            witness = None
            if node_digests is not None:
                try:
                    # The complete input pass already checked these raw rows.
                    # Accounting may change their dependencies, so witness those
                    # freshly after projection. No await/custom hook intervenes.
                    dependency, memo = _witness(dependencies, _size=True)
                    raw_digest, raw_size, raw_memo = node_digests[start // self.CHUNK]
                    # Combined memo indexes can widen a 2-byte GET to 5 bytes.
                    # Memo tables can grow 4x; near either old bound keep the
                    # original combined-witness path, allowing for framing too.
                    if (3 * (raw_size + len(dependency) + 64) <= _BoundedBytes.LIMIT
                            and 4 * (raw_memo + memo + 64) <= _BoundedBytes.LIMIT * 4):
                        witness = hashlib.sha256(b'placement-parts\0' + raw_digest +
                            hashlib.sha256(dependency).digest()).digest()
                except (Unsupported, pickle.PicklingError, RecursionError, TypeError, ValueError):
                    pass  # Keep the original complete fragment/fallback path.
            encoded, token, summary = self._part((owner, 'nodes', start, 'projection'),
                (fragment, dependencies), reserved,
                project=lambda value: _stored_nodes(value[0], turns, receipts),
                summarize=pending_execution_nodes, witness=witness)
            observation |= summary[0]
            voice |= summary[1]
            if encoded != b'[]':
                parts.append((encoded, token))
        return parts, (observation, voice)

    def prepare(self, owner, tree):
        result, _ = self._prepare(owner, tree, reserved=self._reserved({}))
        return result

    def _prepare(self, owner, tree, *, previous=None, reserved=0, node_parts=None):
        if (type(owner) is not str or len(owner) > 200 or type(tree) is not dict
                or any(type(key) is not str or len(key) > 200 for key in tree)):
            if node_parts is not None:
                tree = {**tree, 'nodes': [row for encoded, _ in node_parts for row in json.loads(encoded)]}
            return prepare(tree), None
        fragments, signature = [], []
        cacheable = True
        for name in sorted(set(tree) | ({'nodes'} if node_parts is not None else set())):
            value = tree.get(name)
            if name == 'nodes' and node_parts is not None:
                parts, chunked = node_parts, True
            elif type(value) is list and len(value) >= self.CHUNK:
                parts = [self._part((owner, name, start), value[start:start + self.CHUNK], reserved)[:2]
                         for start in range(0, len(value), self.CHUNK)]
                chunked = True
            else:
                parts = [self._part((owner, name, None), value, reserved)[:2]]
                chunked = False
            tokens = tuple(token for _, token in parts)
            cacheable &= all(token is not None for token in tokens)
            signature.append((name, chunked, tokens))
            fragments.append((name, chunked, parts))
        signature = tuple(signature) if cacheable else None
        if signature is not None and signature == previous:
            return None, signature
        fields = []
        for name, chunked, parts in fragments:
            encoded = (b'[' + b','.join(part[1:-1] for part, _ in parts) + b']'
                       if chunked else parts[0][0])
            fields.append(json.dumps(name, ensure_ascii=False).encode('utf-8') + b':' + encoded)
        # A single non-BMP character must not widen copies of an otherwise
        # ASCII execution history. Fragments already contain canonical UTF-8.
        encoded = b'{' + b','.join(fields) + b'}'
        return Prepared(encoded, hashlib.sha256(encoded).hexdigest(), len(encoded)), signature

    def _plan_incremental_retired_update(
        self, tree: dict, cs: _SqliteChunkState, parts: _SqliteDigestParts,
        *, blocked_live_keys: frozenset[tuple] | set[tuple],
    ) -> tuple[dict[str, dict | None], tuple[tuple[str, ...], ...], bool, set[tuple]] | None:
        """Plan a localized 1-4 chunk retiredUsageNodes delta without mutating SQLite."""
        from . import execution_store
        from .session_projection import accounting_projection

        if not cs.canonical_retired or len(parts.retired_chunk_digests) < len(cs.retired_chunk_digests):
            return None
        old_r, new_r = cs.retired_chunk_digests, parts.retired_chunk_digests
        dirty_idx = [i for i in range(len(old_r)) if new_r[i] != old_r[i]]
        dirty_idx.extend(range(len(old_r), len(new_r)))
        if not 1 <= len(dirty_idx) <= 4:
            return None
        raw_retired = tree.get('retiredUsageNodes')
        if type(raw_retired) is not list:
            return None
        other_ids = {
            ident
            for idx, chunk_ids in enumerate(cs.retired_chunk_ids)
            if idx not in dirty_idx
            for ident in chunk_ids
        }
        new_retired_chunk_ids = list(cs.retired_chunk_ids)
        while len(new_retired_chunk_ids) < len(new_r):
            new_retired_chunk_ids.append(())
        retired_changes: dict[str, dict | None] = {}
        retired_live_pairs: set[tuple] = set()
        lossless_dirty = True
        chunk = self.CHUNK
        for idx in dirty_idx:
            raw_slice = raw_retired[idx * chunk:(idx + 1) * chunk]
            proj_slice = accounting_projection({'retiredUsageNodes': raw_slice, 'nodes': []})
            if len(proj_slice) != len(raw_slice):
                return None
            old_ids = cs.retired_chunk_ids[idx] if idx < len(cs.retired_chunk_ids) else ()
            try:
                new_ids = tuple(execution_store._key('retiredUsageNodes', r) for r in proj_slice)
            except (ValueError, KeyError, TypeError):
                return None
            if len(set(new_ids)) != len(new_ids) or any(ident in other_ids for ident in new_ids):
                return None
            slice_pairs = {(r.get('sessionId'), r.get('id')) for r in proj_slice}
            if slice_pairs & blocked_live_keys:
                return None
            # Reject any retired deletion, reordering, or cross-chunk insertion/shift;
            # only exact in-place edits (new_ids == old_ids) or pure tail appends in the
            # final chunk (when no new chunk boundary was crossed) stay on the fast path.
            if idx < len(cs.retired_chunk_ids):
                is_last_old = idx == len(cs.retired_chunk_ids) - 1
                if new_ids != old_ids:
                    if not (
                        is_last_old
                        and len(new_r) == len(old_r)
                        and len(new_ids) > len(old_ids)
                        and new_ids[:len(old_ids)] == old_ids
                    ):
                        return None
            else:
                # Appending a new trailing chunk is safe only if the previous last chunk kept
                # all its exact prior identities as a prefix (no element shifted out across boundary).
                prev_last_idx = len(cs.retired_chunk_ids) - 1
                if prev_last_idx >= 0 and prev_last_idx in dirty_idx:
                    prev_old = cs.retired_chunk_ids[prev_last_idx]
                    if new_retired_chunk_ids[prev_last_idx][:len(prev_old)] != prev_old:
                        return None
            other_ids.update(new_ids)
            retired_live_pairs.update(slice_pairs)
            for ident, row in zip(new_ids, proj_slice):
                retired_changes[ident] = row
            new_retired_chunk_ids[idx] = new_ids
            if proj_slice != raw_slice:
                lossless_dirty = False
        return retired_changes, tuple(new_retired_chunk_ids), lossless_dirty, retired_live_pairs

    def _plan_incremental_nodes_update(
        self, db, identity: str, tree: dict, prev: SqliteExecutionEntry,
        parts: _SqliteDigestParts,
        *, first_dirty: int, staged_retired: dict[str, dict | None] | None = None,
        retired_live_pairs: set[tuple] | None = None,
    ) -> tuple[
        dict[str, dict | None], dict[str, dict], bool,
        tuple[tuple[str, ...], ...], tuple[frozenset[tuple], ...], bool, bool,
    ] | None:
        """Plan a localized tail 1-4 chunk nodes delta without mutating SQLite."""
        from . import execution_store
        from .session_projection import _stored_nodes_with_dropped, accounting_projection

        cs = prev.chunk_state
        old_n, new_n = cs.node_chunk_digests, parts.node_chunk_digests
        if max(len(old_n), len(new_n)) - first_dirty > 4:
            return None
        raw_nodes = tree.get('nodes')
        if type(raw_nodes) is not list:
            return None
        chunk = self.CHUNK
        dirty_raw = raw_nodes[first_dirty * chunk:]
        old_tail_ids = [ident for chunk_ids in cs.node_chunk_ids[first_dirty:] for ident in chunk_ids]
        prefix_ids = {ident for chunk_ids in cs.node_chunk_ids[:first_dirty] for ident in chunk_ids}

        prefix_live_keys: set[tuple] = set()
        for live_set in cs.node_chunk_live_keys[:first_dirty]:
            prefix_live_keys.update(live_set)

        old_dirty_live: set[tuple] = set()
        for live_set in cs.node_chunk_live_keys[first_dirty:]:
            old_dirty_live.update(live_set)

        receipts_map: dict[tuple, dict] = {}
        receipt_changes: dict[str, dict] = {}
        receipt_override = False
        dirty_live_keys: set[tuple] = set()
        for r in dirty_raw:
            if not isinstance(r, dict):
                continue
            if r.get('kind') in ('llm', 'worker') and (
                r.get('canonicalHistory')
                or r.get('nativeHistory')
                or any(k in r for k in ('assignmentId', 'assignmentRevision', 'assignmentReservation'))
            ):
                # Canonical/native/assignment-bearing accounting rows can interact subtly with
                # prior receipts; fall back to full stored_execution() + sync_tree().
                return None
            if r.get('liveObservation') and r.get('kind') in ('llm', 'worker') and r.get('id'):
                live_key = (r.get('sessionId'), r['id'])
                if live_key in receipts_map or live_key in prefix_live_keys:
                    return None
                dirty_live_keys.add(live_key)
                rkey = execution_store._key('retiredUsageNodes', r)
                if staged_retired is not None and rkey in staged_retired:
                    prior = staged_retired[rkey]
                else:
                    prior_entry = execution_store.read_entry(
                        db, prev.reference, 'retiredUsageNodes', rkey, owner=(identity,)
                    )
                    prior = prior_entry['value'] if prior_entry is not None else None
                if prior is not None and (r.get('revision', 0), bool(r.get('endedAt'))) < (
                    prior.get('revision', 0), bool(prior.get('endedAt'))
                ):
                    return None
                projected = accounting_projection(
                    {'retiredUsageNodes': [prior] if prior is not None else [], 'nodes': [r]}
                )
                if not projected:
                    return None
                receipt = projected[0]
                receipts_map[live_key] = receipt
                if prior is None:
                    different = True
                else:
                    try:
                        different = (
                            json.dumps(prior, sort_keys=True, separators=(',', ':'))
                            != json.dumps(receipt, sort_keys=True, separators=(',', ':'))
                        )
                    except TypeError:
                        return None
                if different:
                    receipt_changes[rkey] = receipt
                    receipt_override = True

        # If any previously live llm/worker node (including a canonicalHistory row) disappeared
        # or changed flags/id in the dirty tail, fall back so accounting_projection recalculates.
        if old_dirty_live - dirty_live_keys:
            return None

        stored_tail, dropped_llm = _stored_nodes_with_dropped(dirty_raw, cs.turn_ids, receipts_map)
        try:
            new_tail_ids = [execution_store._key('nodes', r) for r in stored_tail]
        except (ValueError, KeyError, TypeError):
            return None
        if len(set(new_tail_ids)) != len(new_tail_ids) or any(ident in prefix_ids for ident in new_tail_ids):
            return None

        old_pos = {ident: p for p, ident in enumerate(old_tail_ids)}
        last_p, seen_new = -1, False
        for ident in new_tail_ids:
            p = old_pos.get(ident)
            if p is not None:
                if seen_new or p <= last_p:
                    return None
                last_p = p
            else:
                seen_new = True

        removed_tail = [ident for ident in old_tail_ids if ident not in new_tail_ids]
        if removed_tail and (cs.live_node_receipt_keys or retired_live_pairs):
            return None

        node_changes: dict[str, dict | None] = {ident: None for ident in removed_tail}
        for ident, row in zip(new_tail_ids, stored_tail):
            node_changes[ident] = row

        tail_chunk_ids: list[tuple[str, ...]] = []
        tail_chunk_live_keys: list[frozenset[tuple]] = []
        seen_tail_ids: set[str] = set()
        s_idx = 0
        for start in range(0, len(dirty_raw), chunk):
            slice_ids: list[str] = []
            slice_live: set[tuple] = set()
            for r in dirty_raw[start:start + chunk]:
                if not isinstance(r, dict):
                    return None
                rid = r.get('id')
                if not isinstance(rid, str) or rid in seen_tail_ids:
                    return None
                seen_tail_ids.add(rid)
                if (
                    r.get('liveObservation')
                    and r.get('kind') in ('llm', 'worker')
                    and not r.get('nativeHistory')
                ):
                    slice_live.add((r.get('sessionId'), rid))
                if s_idx < len(stored_tail) and stored_tail[s_idx].get('id') == rid:
                    slice_ids.append(new_tail_ids[s_idx])
                    s_idx += 1
            tail_chunk_ids.append(tuple(slice_ids))
            tail_chunk_live_keys.append(frozenset(slice_live))
        if s_idx != len(stored_tail):
            return None
        lossless_nodes = len(dirty_raw) == len(stored_tail) and dirty_raw == stored_tail
        return (
            node_changes,
            receipt_changes,
            receipt_override,
            cs.node_chunk_ids[:first_dirty] + tuple(tail_chunk_ids),
            cs.node_chunk_live_keys[:first_dirty] + tuple(tail_chunk_live_keys),
            lossless_nodes,
            dropped_llm,
        )

    def _try_incremental_sqlite_update(
        self, db, identity: str, tree: dict, prev: SqliteExecutionEntry, parts: _SqliteDigestParts
    ) -> tuple[dict, int, _SqliteChunkState, bool] | None:
        """Apply localized 1-4 chunk nodes and/or retiredUsageNodes deltas via replace_records()."""
        from . import execution_store

        cs = prev.chunk_state
        if cs is None or parts.turns_digest != cs.turns_digest:
            return None
        fields_arg = (
            {k: v for k, v in tree.items() if k not in ('nodes', 'turns', 'retiredUsageNodes', 'plan')}
            if parts.fields_digest != cs.fields_digest
            else None
        )
        if not prev.lossless and fields_arg is not None and 'aggregateUsage' in fields_arg:
            return None
        nodes_changed = parts.node_chunk_digests != cs.node_chunk_digests
        retired_changed = parts.retired_digest != cs.retired_digest
        if not nodes_changed and not retired_changed:
            return None

        first_dirty = len(cs.node_chunk_digests)
        if nodes_changed:
            old_n, new_n = cs.node_chunk_digests, parts.node_chunk_digests
            first_dirty = 0
            limit = min(len(old_n), len(new_n))
            while first_dirty < limit and old_n[first_dirty] == new_n[first_dirty]:
                first_dirty += 1

        retired_changes: dict[str, dict | None] | None = None
        new_retired_chunk_ids = cs.retired_chunk_ids
        lossless_retired = True
        retired_live_pairs: set[tuple] | None = None
        if retired_changed:
            if nodes_changed:
                blocked_live = (
                    frozenset().union(*cs.node_chunk_live_keys[:first_dirty])
                    if first_dirty > 0
                    else frozenset()
                )
            else:
                blocked_live = cs.live_node_receipt_keys
            retired_plan = self._plan_incremental_retired_update(
                tree, cs, parts, blocked_live_keys=blocked_live,
            )
            if retired_plan is None:
                return None
            retired_changes, new_retired_chunk_ids, lossless_retired, retired_live_pairs = retired_plan

        node_changes: dict[str, dict | None] | None = None
        receipt_changes: dict[str, dict] = {}
        receipt_override = False
        new_node_chunk_ids = cs.node_chunk_ids
        new_node_chunk_live = cs.node_chunk_live_keys
        lossless_nodes = True
        dropped_llm = False
        if nodes_changed:
            nodes_plan = self._plan_incremental_nodes_update(
                db, identity, tree, prev, parts,
                first_dirty=first_dirty,
                staged_retired=retired_changes,
                retired_live_pairs=retired_live_pairs,
            )
            if nodes_plan is None:
                return None
            (
                node_changes,
                receipt_changes,
                receipt_override,
                new_node_chunk_ids,
                new_node_chunk_live,
                lossless_nodes,
                dropped_llm,
            ) = nodes_plan

        changes: dict[str, dict] = {}
        if node_changes is not None:
            changes['nodes'] = node_changes
        if retired_changes is not None or receipt_changes:
            merged_retired: dict[str, dict | None] = dict(retired_changes) if retired_changes is not None else {}
            merged_retired.update(receipt_changes)
            changes['retiredUsageNodes'] = merged_retired

        ref = execution_store.replace_records(
            db, prev.reference, changes, fields=fields_arg, owner=(identity,)
        )
        stored_fields_digest = parts.fields_digest
        if dropped_llm and 'aggregateUsage' in tree:
            from .execution import rollup
            stored_nodes = execution_store.read_collection(db, ref, 'nodes', owner=(identity,))
            recomputed = rollup([r for r in stored_nodes if r.get('kind') == 'llm'])
            if recomputed != tree['aggregateUsage']:
                updated_fields = {
                    **(
                        fields_arg
                        if fields_arg is not None
                        else {k: v for k, v in tree.items() if k not in ('nodes', 'turns', 'retiredUsageNodes', 'plan')}
                    ),
                    'aggregateUsage': recomputed,
                }
                ref = execution_store.replace_records(db, ref, {}, fields=updated_fields, owner=(identity,))
                stored_fields_digest = b''
        gen = execution_store.current_generation(db, ref, owner=(identity,))
        canonical_retired = (
            (lossless_retired if retired_changed else cs.canonical_retired)
            and not receipt_override
        )
        new_cs = replace(
            cs,
            node_chunk_digests=parts.node_chunk_digests if nodes_changed else cs.node_chunk_digests,
            node_chunk_ids=new_node_chunk_ids,
            node_chunk_live_keys=new_node_chunk_live,
            retired_digest=parts.retired_digest if retired_changed else cs.retired_digest,
            retired_chunk_digests=parts.retired_chunk_digests if retired_changed else cs.retired_chunk_digests,
            retired_chunk_ids=new_retired_chunk_ids,
            fields_digest=stored_fields_digest,
            live_node_receipt_keys=(
                (frozenset().union(*new_node_chunk_live) if new_node_chunk_live else frozenset())
                if nodes_changed
                else cs.live_node_receipt_keys
            ),
            canonical_retired=canonical_retired,
        )
        lossless_now = (
            prev.lossless
            and lossless_retired
            and lossless_nodes
            and not receipt_override
            and 'plan' not in tree
            and frozenset(tree.keys()) == prev.tree_keys
        )
        return ref, gen, new_cs, lossless_now

    def _stored_sqlite(self, db, session, tree, pending):
        """Persist a large or v3-backed plain-dict execution tree into SQLite execution_rows."""
        from . import execution_store
        from .cold_display import ColdRecord
        from .session_projection import stored_execution

        identity = session['id']
        owner = (id(session), session.get('runtimeSessionId'), session.get('workspace'))
        eligible_owner = all(type(value) in (str, type(None)) for value in owner[1:])
        raw_prev = self.references.get(identity) if eligible_owner else None
        prev_sqlite = raw_prev if isinstance(raw_prev, SqliteExecutionEntry) and raw_prev.owner == owner else None
        if prev_sqlite is None and eligible_owner:
            seed = getattr(session, '_exposed_v3_seed', None)
            if (
                isinstance(seed, tuple)
                and len(seed) == 2
                and seed[0] == id(tree)
                and isinstance(seed[1], SqliteExecutionEntry)
                and seed[1].owner == owner
            ):
                prev_sqlite = seed[1]
        exposed = getattr(session, '_exposed_v3_ref', None)
        existing_v3 = (
            prev_sqlite.reference
            if prev_sqlite is not None
            else (
                exposed
                if execution_store.is_sqlite_reference(exposed) and exposed.get('$sqliteExecution') == identity
                else None
            )
        )

        is_plain = type(tree) is dict and all(type(key) is str for key in tree)
        large = existing_v3 is not None or (
            is_plain
            and (
                (type(tree.get('retiredUsageNodes')) is list and len(tree['retiredUsageNodes']) >= self.CHUNK)
                or (type(tree.get('nodes')) is list and len(tree['nodes']) >= self.CHUNK)
            )
        )
        if not large:
            value = stored_execution(tree)
            if (
                len(value.get('retiredUsageNodes', ())) < self.CHUNK
                and len(value.get('nodes', ())) < self.CHUNK
            ):
                if execution_store.has_any_rows(db):
                    execution_store.delete_session(db, identity)
                pending[identity] = None
                return value, None
        else:
            value = None

        parts = _sqlite_digest_parts(tree) if is_plain else None
        digest = parts.digest if parts is not None else None
        live_prev = (
            prev_sqlite is not None
            and execution_store.verify_live_reference(
                db, prev_sqlite.reference, owner=(identity,), expected_generation=prev_sqlite.generation
            )
            is not None
        )
        if digest is not None and live_prev and prev_sqlite.input_digest == digest:
            # Revalidate cooling eligibility against live tree keys (e.g. a newly added
            # `plan` is excluded from `digest` and must never be dropped by cooling).
            can_cool = (
                (prev_sqlite.lossless or prev_sqlite.promotable)
                and is_plain
                and 'plan' not in tree
                and frozenset(tree.keys()) == prev_sqlite.tree_keys
            )
            active_status = session.get('status') in {'working', 'running', 'starting', 'stopping'}
            already_borrowed = prev_sqlite.exclusive_failed_tree_id == id(tree)
            should_promote = can_cool and active_status and not already_borrowed
            pending[identity] = PendingSqliteExecution(
                prev_sqlite, id(tree), can_cool=can_cool, should_promote=should_promote, reused=True,
            )
            return None, copy.deepcopy(prev_sqlite.reference)

        if not db.in_transaction:
            db.execute('BEGIN')
        db.execute('SAVEPOINT v3_persist')
        incremental = None
        if parts is not None and live_prev and value is None:
            try:
                incremental = self._try_incremental_sqlite_update(db, identity, tree, prev_sqlite, parts)
            except ValueError:
                db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                incremental = None
            except BaseException:
                db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                db.execute('RELEASE SAVEPOINT v3_persist')
                raise

        same_failed = (
            prev_sqlite is not None and prev_sqlite.exclusive_failed_tree_id == id(tree)
        )
        prev_failed_saves = prev_sqlite.exclusive_failed_saves if same_failed else 0
        # Periodically retry exclusive ownership on mutated trees so a transient stack-frame
        # reference during the first SQLite save does not permanently block promotion.
        retry_exclusive = same_failed and prev_failed_saves >= _EXCLUSIVE_RETRY_INTERVAL
        prev_failed_id = id(tree) if (same_failed and not retry_exclusive) else None
        next_failed_saves = (prev_failed_saves + 1) if (same_failed and not retry_exclusive) else 0

        if incremental is not None:
            reference, generation, chunk_state, lossless = incremental
            promotable = lossless
            db.execute('RELEASE SAVEPOINT v3_persist')
        else:
            if value is None:
                value = stored_execution(tree)
            base_eligible = (
                is_plain
                and isinstance(session, ColdRecord)
                and not session.get('historyManaged')
                and 'plan' not in tree
                and len(tree.get('nodes', ())) == len(value.get('nodes', ()))
                and len(tree.get('turns', ())) == len(value.get('turns', ()))
                and not any(
                    isinstance(row, dict) and (row.get('canonicalHistory') or row.get('nativeHistory'))
                    for row in tree.get('nodes', ())
                )
            )
            lossless = bool(base_eligible and tree == value)
            # Skip full live-tree promotability scan while exclusive-ownership refusal is latched,
            # marking the changed entry unverified (False) until the next periodic retry.
            promotable = lossless or (
                False
                if prev_failed_id is not None
                else bool(base_eligible and _is_promotable_live_tree(tree, value))
            )
            try:
                reference = execution_store.sync_tree(db, (identity,), value, existing_ref=existing_v3)
                generation = execution_store.current_generation(db, reference, owner=(identity,))
                db.execute('RELEASE SAVEPOINT v3_persist')
            except ValueError:
                db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                db.execute('RELEASE SAVEPOINT v3_persist')
                return self.stored(db, session, tree, pending, use_sqlite=False)
            except BaseException:
                db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                db.execute('RELEASE SAVEPOINT v3_persist')
                raise
            chunk_state = _build_sqlite_chunk_state(tree, value, parts) if parts is not None else None

        if eligible_owner:
            tree_keys = frozenset(tree.keys()) if is_plain else frozenset()
            entry = SqliteExecutionEntry(
                owner=owner,
                input_digest=digest,
                reference=copy.deepcopy(reference),
                generation=generation,
                lossless=lossless,
                promotable=promotable,
                tree_keys=tree_keys,
                exclusive_failed_tree_id=prev_failed_id,
                exclusive_failed_saves=next_failed_saves,
                chunk_state=chunk_state,
            )
            can_cool = (lossless or promotable) and is_plain and 'plan' not in tree
            should_promote = can_cool and prev_failed_id is None
            pending[identity] = PendingSqliteExecution(
                entry, id(tree), can_cool=can_cool, should_promote=should_promote, reused=False,
            )
        else:
            pending[identity] = None
        return None, reference

    def stored(self, db, session, tree, pending, *, use_sqlite=False):
        """Prepare or reuse the existing committed execution projection.

        Every use witnesses original content before any conversion. Only a
        matching owner, successful pointer commit and verified resource allow
        skipping conversion. Changed input follows the canonical projection.
        """
        if use_sqlite:
            return self._stored_sqlite(db, session, tree, pending)
        from .cold_display import execution_reference
        from .session_projection import _stored_execution_fields, _stored_nodes
        from . import resource_files
        identity = session['id']
        owner = (id(session), session.get('runtimeSessionId'), session.get('workspace'))
        raw_previous = (self.references.get(identity)
                        if all(type(value) in (str, type(None)) for value in owner[1:]) else None)
        previous = raw_previous if isinstance(raw_previous, ReferenceEntry) else None
        # A small ordinary tree cannot produce a resource-sized accounting
        # projection. Do not add a content pass there. Witness before projection
        # otherwise: custom projection hooks may mutate their own source.
        large = (type(tree) is dict and all(type(key) is str for key in tree)
                 and sum(len(rows) for rows in (tree.get('nodes'), tree.get('retiredUsageNodes'))
                         if type(rows) is list) >= self.CHUNK)
        witnessed = _input_digest(tree) if large or (previous is not None and previous.input_digest is not None) else None
        digest, retired_digest, node_digests = witnessed if witnessed is not None else (None, None, None)
        if (digest is not None and previous is not None and previous.owner == owner
                and previous.input_digest == digest and previous.projection is not None):
            resource = resource_files.reuse_reference(db, previous.resource)
            if resource is not None:
                pending[identity] = previous
                return None, {**resource, **dict(previous.projection)}
        validated_retired = None
        def retired(rows):
            nonlocal validated_retired
            # The existing input pass already witnessed these exact values.
            # Reuse their shape validation, not a retained copy of old rows.
            if (retired_digest is not None and previous is not None
                    and previous.owner == owner and previous.retired_digest == retired_digest):
                canonical = rows
            else:
                canonical = _canonical_retired(rows) if digest is not None else None
            if canonical is not None:
                validated_retired = retired_digest
            return canonical if canonical is not None else self.retired(identity, rows, self._reserved(pending))
        value, turns, receipts = _stored_execution_fields(tree, _retired=retired)
        # Encoded nodes are an explicit part of preparation, not a partial
        # canonical tree masquerading as complete. Inline/unsupported values
        # still take the ordinary projection and retain Python representations.
        placements = (self.placements(identity, tree.get('nodes', []), turns, receipts, self._reserved(pending),
                                      node_digests=node_digests)
                      if digest is not None and len(receipts) >= self.CHUNK else None)
        node_parts, node_summary = placements if placements is not None else (None, (False, False))
        if node_parts is None:
            value['nodes'] = _stored_nodes(tree.get('nodes', []), turns, receipts)
        if len(value.get('retiredUsageNodes', ())) < self.CHUNK:
            return value, None
        resource = self.reference(db, session, value, pending, node_parts=node_parts)
        projection = execution_reference(db, value, resource=resource, node_summary=node_summary)
        entry = pending.get(identity)
        if entry is not None and digest is not None:
            summary = tuple((key, projection[key]) for key in (
                'executionProjection', 'pendingObservation', 'pendingWork', 'pendingVoice'))
            charge = (sys.getsizeof(digest) + sys.getsizeof(validated_retired) + sys.getsizeof(summary)
                      + sum(sys.getsizeof(pair) + sys.getsizeof(pair[0])
                            + sys.getsizeof(pair[1]) for pair in summary))
            difference = charge - entry.input_charge
            updated = replace(entry, input_digest=digest, retired_digest=validated_retired,
                              projection=summary, input_charge=charge,
                              charge=entry.charge + difference)
            reserved = self._reserved({**pending, identity: updated})
            if reserved <= self.MAX_BYTES:
                pending[identity] = updated
                self._trim_encoding(reserved)
        return None, projection

    def reference(self, db, session, tree, pending, *, node_parts=None):
        """Reuse only complete freshly witnessed, successfully committed files."""
        from . import resource_files
        identity = session['id']
        owner = (id(session), session.get('runtimeSessionId'), session.get('workspace'))
        eligible = all(type(value) in (str, type(None)) for value in owner[1:])
        raw_previous = self.references.get(identity) if eligible else None
        previous = raw_previous if isinstance(raw_previous, ReferenceEntry) else None
        if previous is not None and previous.owner != owner:
            previous = None
        prepared, signature = self._prepare(identity, tree,
            previous=previous.signature if previous is not None else None,
            reserved=self._reserved(pending), node_parts=node_parts)
        if prepared is None:
            reference = resource_files.reuse_reference(db, previous.resource)
            if reference is not None:
                pending[identity] = previous
                return reference
            # Missing or changed storage evidence keeps ordinary preparation,
            # adoption and complete file validation, never a dangling pointer.
            prepared, signature = self._prepare(identity, tree, reserved=self._reserved(pending),
                                               node_parts=node_parts)
        fresh_state = {}
        reference = resource_files.put_prepared(db, prepared, fresh_out=fresh_state)
        pending[identity] = None
        if signature is not None and eligible:
            resource = resource_files.validate_reference(
                db, reference, freshly_written=bool(fresh_state.get('fresh')))
            if resource is not None:
                charge = (1024 + sys.getsizeof(identity) + sys.getsizeof(owner)
                    + sum(sys.getsizeof(value) for value in owner)
                    + sys.getsizeof(signature) + sys.getsizeof(resource.source.indexed)
                    + sys.getsizeof(str(resource.source.directory))
                    + sum(sys.getsizeof(field) + sys.getsizeof(field[0]) + sys.getsizeof(field[2])
                          + sum(sys.getsizeof(token) for token in field[2]) for field in signature))
                if charge + self._reserved(pending) <= self.MAX_BYTES:
                    pending[identity] = ReferenceEntry(owner, signature, resource, charge)
                    reserved = self._reserved(pending)
                    self._trim_encoding(reserved)
        return reference

    def committed(self, pending, owners, deleted=()):
        """Failed transactions never promote or replace reference evidence."""
        from .cold_display import ColdRecord, MARKER, exclusively_owned
        from .execution_working_set import PendingExecution
        def current(identity, entry):
            owner = owners.get(identity)
            if identity in deleted or owner is None or owner.get('historyManaged'):
                return False
            key = (id(owner), owner.get('runtimeSessionId'), owner.get('workspace'))
            return (all(type(value) in (str, type(None)) for value in key[1:])
                    and key == entry.owner and dict.__contains__(owner, 'execution')
                    and 'execution' not in dict.get(owner, MARKER, {}))
        for identity, entry in tuple(self.references.items()):
            if not current(identity, entry):
                self.references.pop(identity)
        for identity, entry in pending.items():
            self.references.pop(identity, None)
            if isinstance(entry, PendingExecution):
                owner = owners.get(identity)
                if identity not in deleted and owner is not None:
                    entry.committed(owner)
            elif isinstance(entry, PendingSqliteExecution):
                sqlite_entry = entry.sqlite_entry
                if current(identity, sqlite_entry):
                    owner = owners.get(identity)
                    can_promote = (
                        entry.should_promote
                        and entry.can_cool
                        and isinstance(owner, ColdRecord)
                        and getattr(owner, '_working_execution', None) is None
                        and id(dict.get(owner, 'execution')) == entry.raw_tree_id
                    )
                    if can_promote and exclusively_owned(owner, 'execution'):
                        # Promote exclusively owned executions to cold v3 so
                        # subsequent turns use WorkingExecution + UsagePrefix
                        # and write O(changed rows). Preserve full live fields
                        # for any currently-active rows in WorkingExecution.current.
                        raw_tree = dict.get(owner, 'execution')
                        active_nodes = active_turns = ()
                        if isinstance(raw_tree, dict) and not sqlite_entry.lossless:
                            from . import execution_records as records
                            active_nodes = [
                                row for row in raw_tree.get('nodes', ()) if records.is_active(row)
                            ]
                            active_turns = [
                                row for row in raw_tree.get('turns', ()) if records.is_active(row)
                            ]
                        dict.setdefault(owner, MARKER, {})['execution'] = copy.deepcopy(sqlite_entry.reference)
                        dict.pop(owner, 'execution', None)
                        for attr in ('_exposed_v3_ref', '_exposed_v3_seed', '_sqlite_generation'):
                            if hasattr(owner, attr):
                                delattr(owner, attr)
                        if active_nodes or active_turns:
                            from .execution_working_set import WorkingExecution
                            owner._working_execution = WorkingExecution.from_promoted(
                                owner, sqlite_entry.reference, active_nodes, active_turns,
                            )
                    else:
                        if can_promote:
                            sqlite_entry = replace(
                                sqlite_entry,
                                exclusive_failed_tree_id=entry.raw_tree_id,
                                exclusive_failed_saves=1,
                            )
                        self.references[identity] = sqlite_entry
                        if isinstance(owner, ColdRecord):
                            # Keep _exposed_v3_ref flags fresh so later idle retirement
                            # never commits stale pre-edit pendingWork/pendingObservation flags.
                            owner._exposed_v3_ref = copy.deepcopy(sqlite_entry.reference)
                            if hasattr(owner, '_exposed_v3_seed'):
                                del owner._exposed_v3_seed
            elif entry is not None and current(identity, entry):
                self.references[identity] = entry

    def retain(self, owners):
        for owner in tuple(self.references):
            if owner not in owners:
                self.references.pop(owner)
        for key in tuple(self.entries):
            if key[0] not in owners:
                self.bytes -= self.entries.pop(key)[2]
        for owner in tuple(self.accounting):
            if owner not in owners:
                self.accounting_bytes -= self.accounting.pop(owner)[2]
