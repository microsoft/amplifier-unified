"""Canonical current mutation separate from detached historical execution reads.

Only ColdRecord-owned, unexposed durable bodies enter this path. Ordinary
mutable full dictionaries keep their existing save semantics. No recursive
mutation wrappers or unverified dirty flags are involved: every resident current
record is projected afresh, including nested aliases, on its owner's save.
"""
from __future__ import annotations

import copy
import json
from contextlib import contextmanager
from dataclasses import dataclass

from . import execution_records as records


def _owner(session):
    # Runtime replacement and moving a chat do not replace its history owner.
    # Individual rows retain their existing source/producer/account identities.
    return (session['id'],)


class LegacyExecution(ValueError):
    """An older complete mutable representation cannot use keyed records."""


KEYED_PROJECTIONS = frozenset({2, 3})


def _stored(db, reference, *, expected_generation=None):
    from .cold_display import load
    if reference.get('executionProjection') == 3 and expected_generation is not None:
        from . import execution_store
        return execution_store.materialize(
            db, reference, budget=execution_store.ReadBudget(expected_generation=expected_generation)
        )
    if reference.get('executionProjection') in KEYED_PROJECTIONS:
        return records.materialize(db, reference)
    return load(db, reference)


class WorkingExecution:
    def __init__(self, session, reference, *, legacy=None):
        self.db = session.db
        self.owner = _owner(session)
        self.reference = copy.deepcopy(reference)
        self._legacy_read = None
        self._expected_generation = getattr(session, '_sqlite_generation', None)
        if reference.get('executionProjection') in KEYED_PROJECTIONS:
            self.current = records.read_active(self.db, reference, owner=self.owner)
        else:
            # One legacy ownership transition, not a repeated current update.
            value = _stored(self.db, reference) if legacy is None else legacy
            for kind in records.COLLECTIONS:
                try:
                    identities = [records.key(kind, row) for row in value.get(kind, [])]
                except (ValueError, AttributeError):
                    raise LegacyExecution() from None
                if len(identities) != len(set(identities)):
                    raise LegacyExecution()
            self.current = {name: value for name, value in value.items() if name not in records.COLLECTIONS}
            self.current.update({kind: [row for row in value.get(kind, []) if records.is_active(row)]
                                 for kind in records.COLLECTIONS})
            if legacy is not None:
                self.current = copy.deepcopy(self.current)
        self.admitted = {kind: {records.key(kind, row) for row in self.current[kind]}
                         for kind in records.COLLECTIONS}
        self.usage_prefix = None
        self._usage_stage = None
        self._staged_retired = None

    @classmethod
    def from_promoted(cls, session, reference, active_nodes, active_turns):
        """Attach directly to a freshly promoted cold SQLite v3 execution without losing active live fields."""
        self = cls(session, reference)
        self.current['nodes'] = list(active_nodes)
        self.current['turns'] = list(active_turns)
        # Drop any active receipt already represented by a resident live llm/worker node so
        # stage() always derives it from the live node rather than re-writing a stale copy.
        live_accounting_keys = {
            records.key('retiredUsageNodes', row)
            for row in self.current['nodes']
            if row.get('kind') in {'llm', 'worker'}
        }
        if live_accounting_keys and self.current.get('retiredUsageNodes'):
            self.current['retiredUsageNodes'] = [
                row for row in self.current['retiredUsageNodes']
                if records.key('retiredUsageNodes', row) not in live_accounting_keys
            ]
        self.admitted = {kind: {records.key(kind, row) for row in self.current[kind]}
                         for kind in records.COLLECTIONS}
        return self

    def _stored(self, *, detach=True):
        if self._legacy_read is not None and self._legacy_read[0] == self.reference:
            # Each public read used to receive an independent JSON value.
            # Only private read-only projections may borrow this verified input.
            return copy.deepcopy(self._legacy_read[1]) if detach else self._legacy_read[1]
        return _stored(self.db, self.reference, expected_generation=self._expected_generation)

    def record(self, kind, identity, *, derived=False):
        present = next((row for row in self.current[kind] if records.key(kind, row) == identity), None)
        if present is not None:
            return present
        if self.reference.get('executionProjection') in KEYED_PROJECTIONS:
            value = records.read_record(self.db, self.reference, kind, identity, owner=self.owner)
        else:
            value = next((row for row in self._stored().get(kind, [])
                          if records.key(kind, row) == identity), None)
        if value is not None:
            if kind in ('nodes', 'turns') and not derived:
                # Absence is an ordinary append lookup. Only obtaining a real
                # historical mutable row invalidates the earlier contribution.
                self.usage_prefix = None
            self.current[kind].append(value)
            self.admitted[kind].add(identity)
        return value

    def _complete(self, *, detach_current=False, collections=records.COLLECTIONS, borrow_stored=False):
        current = copy.deepcopy(self.current) if detach_current else self.current
        value = {name: item for name, item in current.items() if name not in records.COLLECTIONS}
        if self.reference.get('executionProjection') in KEYED_PROJECTIONS and collections != records.COLLECTIONS:
            stored = {kind: records.read_collection(self.db, self.reference, kind, owner=self.owner)
                      for kind in collections}
        else:
            stored = self._stored(detach=not borrow_stored)
        for kind in collections:
            changes = {records.key(kind, row): row for row in current[kind]}
            rows = []
            for row in stored.get(kind, []):
                identity = records.key(kind, row)
                if identity in changes or identity not in self.admitted[kind]:
                    rows.append(changes.pop(identity, row))
            rows.extend(changes.values())
            value[kind] = rows
        return value

    def snapshot(self):
        """Full detached read, without handing historical mutation to a caller."""
        # Durable JSON reads are already detached. Copy only the mutable current
        # overlay, preserving its internal aliases, not the completed ledger.
        return self._complete(detach_current=True)

    def _native_activity_input(self):
        # Native selection/rollup only read rows and replace the returned outer
        # aggregate. No historical row escapes to a mutable caller or owner.
        # Without a matching operation-local binding, the normal read detaches.
        return self._complete(detach_current=True, borrow_stored=True)

    def _v3_budget(self):
        if self._expected_generation is None:
            return None
        from . import execution_store
        return execution_store.ReadBudget(expected_generation=self._expected_generation)

    def _native_activity_v3_turns(self):
        """Read only turns for v3 native-activity selection without materializing nodes."""
        if self.reference.get('executionProjection') != 3:
            return None
        return self._complete(detach_current=True, collections=('turns',), borrow_stored=True)

    def _native_activity_v3_has_native_history_nodes(self, *, check_nodes: bool = True):
        """Check whether any live/stored v3 node has truthy `nativeHistory`, enforcing ReadBudget."""
        if self.reference.get('executionProjection') != 3:
            return None
        from . import execution_store
        import sqlite3

        if check_nodes and any(row.get('nativeHistory') for row in self.current['nodes']):
            return True
        try:
            overridden = {records.key('nodes', row) for row in self.current['nodes']} if check_nodes else set()
        except ValueError:
            return None
        deleted = self.admitted['nodes'] - overridden if check_nodes else set()
        try:
            return execution_store.has_native_history_nodes(
                self.db,
                self.reference,
                owner=self.owner,
                budget=self._v3_budget(),
                overridden=overridden,
                deleted=deleted,
                check_nodes=check_nodes,
            )
        except sqlite3.Error:
            return None

    def admission_check(self, session, call_id, *, need_usage_metrics: bool):
        """Fast SQLite v3 duplicate-ID + in-flight check for capacity.admission().

        Returns ``None`` when a fallback to full ``execution_snapshot()`` is needed,
        otherwise ``(is_duplicate, in_flight_receipts_or_none)``.
        """
        if self.reference.get('executionProjection') != 3:
            return None
        if not isinstance(call_id, str) or not call_id:
            return None
        from . import execution_store
        from .capacity import LIVE
        import sqlite3

        try:
            cur_nodes = {records.key('nodes', r): r for r in self.current['nodes']}
            cur_retired = {records.key('retiredUsageNodes', r): r for r in self.current['retiredUsageNodes']}
        except ValueError:
            return None
        del_nodes = self.admitted['nodes'] - cur_nodes.keys()
        del_retired = self.admitted['retiredUsageNodes'] - cur_retired.keys()
        budget = self._v3_budget()

        # 1. Duplicate call-ID check across resident overlay + SQLite v3 indexes.
        in_overlay = any(r.get('id') == call_id for r in self.current['nodes']) or any(
            r.get('id') == call_id for r in self.current['retiredUsageNodes']
        )
        if in_overlay and budget is None:
            return True, None
        try:
            if execution_store.has_call_id(
                self.db,
                self.reference,
                call_id,
                owner=self.owner,
                budget=budget,
                deleted_nodes=del_nodes,
                deleted_retired=del_retired,
            ) or in_overlay:
                return True, None
        except sqlite3.Error:
            return None

        if need_usage_metrics:
            return False, None

        # 2. Budget disabled: only `inFlightCalls` matters. Because capacity.LIVE is
        #    a strict subset of execution.LIVE_PHASES, every LIVE row has active=1 in
        #    SQLite (or sits in self.current).
        try:
            stored_active = execution_store.read_active_admission_rows(
                self.db, self.reference, owner=self.owner, budget=budget,
            )
        except sqlite3.Error:
            return None

        active_rows = {'nodes': [], 'retiredUsageNodes': []}
        for kind, cur_map, del_set in (
            ('nodes', cur_nodes, del_nodes),
            ('retiredUsageNodes', cur_retired, del_retired),
        ):
            for ident, row in stored_active[kind]:
                if ident in cur_map or ident in del_set:
                    continue
                active_rows[kind].append(row)
            active_rows[kind].extend(self.current[kind])

        root = session['id']
        combined_active = active_rows['nodes'] + active_rows['retiredUsageNodes']
        known_descendants = {root}
        for row in combined_active:
            if row.get('rootSessionId') != root:
                continue
            if row.get('kind') == 'worker' or (row.get('kind') == 'llm' and row.get('admittedAt')):
                if row.get('sessionId'):
                    known_descendants.add(row['sessionId'])

        live_pairs = {}
        for row in combined_active:
            if (
                row.get('kind') == 'llm'
                and row.get('rootSessionId') == root
                and row.get('id')
                and row.get('phase') in LIVE
                and not row.get('endedAt')
            ):
                cand_sid = row.get('sessionId')
                if not cand_sid:
                    # Falsy sessionId can still enter usage_snapshot()'s descendant set
                    # via admitted receipts; fall back for exact parity.
                    return None
                if cand_sid not in known_descendants:
                    # An inactive historical worker/admitted-llm or cold workers row
                    # could authorize this child session; fall back for exact parity.
                    return None
                live_pairs[(cand_sid, row['id'])] = None

        if not live_pairs:
            return False, []

        # Resolve exact winning revision across BOTH `nodes` and `retiredUsageNodes`
        # (including inactive/completed counterparts!) for each live candidate pair.
        # Full materialize() checks expected_generation + fields budget (already
        # enforced above) without charging individual row sizes against ReadBudget.
        row_budget = (
            execution_store.ReadBudget(max_bytes=1 << 62, expected_generation=self._expected_generation)
            if self._expected_generation is not None
            else None
        )
        in_flight = []
        for cand_sid, cand_id in live_pairs:
            matched = []
            node_ident = json.dumps([cand_id], ensure_ascii=False, separators=(',', ':'))
            if node_ident in cur_nodes:
                cand = cur_nodes[node_ident]
            elif node_ident in del_nodes:
                cand = None
            else:
                try:
                    cand = execution_store.read_record(
                        self.db, self.reference, 'nodes', node_ident, owner=self.owner, budget=row_budget,
                    )
                except sqlite3.Error:
                    return None
            if (
                cand is not None
                and cand.get('kind') == 'llm'
                and cand.get('rootSessionId') == root
                and cand.get('sessionId') == cand_sid
            ):
                matched.append(cand)

            ret_ident = json.dumps([cand_sid, cand_id], ensure_ascii=False, separators=(',', ':'))
            if ret_ident in cur_retired:
                cand = cur_retired[ret_ident]
            elif ret_ident in del_retired:
                cand = None
            else:
                try:
                    cand = execution_store.read_record(
                        self.db, self.reference, 'retiredUsageNodes', ret_ident, owner=self.owner, budget=row_budget,
                    )
                except sqlite3.Error:
                    return None
            if (
                cand is not None
                and cand.get('kind') == 'llm'
                and cand.get('rootSessionId') == root
                and cand.get('sessionId') == cand_sid
            ):
                matched.append(cand)

            best = None
            for cand in matched:
                if best is None or not (
                    (cand.get('revision', 0), bool(cand.get('endedAt')))
                    < (best.get('revision', 0), bool(best.get('endedAt')))
                ):
                    best = cand
            if best is not None and best.get('phase') in LIVE and not best.get('endedAt'):
                # Return a detached minimal receipt dict so we never retain an alias
                # into self.current across service._save_changes().
                in_flight.append({'phase': best.get('phase'), 'endedAt': best.get('endedAt')})
        return False, in_flight

    def _native_activity_v3_rollup(self):
        """Return exact llm rollup if no v3 node has nativeHistory, else None."""
        if self.reference.get('executionProjection') != 3:
            return None
        from . import execution_store
        from .execution import rollup

        if any(row.get('nativeHistory') for row in self.current['nodes']):
            return None
        changes = {records.key('nodes', row): row for row in self.current['nodes']}
        budget = (
            execution_store.ReadBudget(expected_generation=self._expected_generation)
            if self._expected_generation is not None
            else None
        )
        import sqlite3

        try:
            stored_rows = execution_store.read_native_activity_nodes(
                self.db, self.reference, owner=self.owner, budget=budget,
            )
        except sqlite3.Error:
            return None
        llm_calls = []
        seen_changes = set()
        for identity, nh_value, llm_node in stored_rows:
            if identity in changes:
                row = changes[identity]
                seen_changes.add(identity)
                if row.get('kind') == 'llm':
                    llm_calls.append(row)
            elif identity not in self.admitted['nodes']:
                if nh_value:
                    return None
                if llm_node is not None:
                    llm_calls.append(llm_node)
        unmatched_llm = [
            (identity, row)
            for identity, row in changes.items()
            if identity not in seen_changes and row.get('kind') == 'llm'
        ]
        if unmatched_llm:
            unmatched_ids = [identity for identity, _ in unmatched_llm]
            if any(identity in self.admitted['nodes'] for identity in unmatched_ids) or (
                execution_store.has_any_identities(
                    self.db,
                    self.reference,
                    'nodes',
                    unmatched_ids,
                    owner=self.owner,
                    budget=budget,
                )
            ):
                # A previously stored non-llm node (admitted or unadmitted) was replaced by an llm node;
                # preserve exact original fold order via complete node sequence.
                full_nodes = self._complete(detach_current=True, collections=('nodes',), borrow_stored=True)['nodes']
                if any(r.get('nativeHistory') for r in full_nodes):
                    return None
                return rollup([r for r in full_nodes if r.get('kind') == 'llm'])
            llm_calls.extend(row for _, row in unmatched_llm)
        return rollup(llm_calls)

    def usage_input(self):
        """Complete ordered accounting inputs, keeping current aliases live."""
        kinds = ('nodes', 'turns')
        if self.reference.get('executionProjection') not in KEYED_PROJECTIONS or any(
                type(row) is not dict or type(row.get('id')) is not str or not row['id']
                for kind in kinds for row in self.current[kind]):
            return self._complete(collections=kinds), False
        stored = records.read_usage(self.db, self.reference, owner=self.owner)
        value = {name: item for name, item in self.current.items() if name not in records.COLLECTIONS}
        for kind in kinds:
            # Node and turn identities are their validated IDs. Avoid encoding
            # every immutable ID again on each usage update; receipt identities
            # remain separately keyed by session and never enter this reader.
            changes = {row['id']: row for row in self.current[kind]}
            admitted = {json.loads(identity)[0] for identity in self.admitted[kind]}
            rows = []
            for row in stored[kind]:
                identity = row['id']
                if identity in changes or identity not in admitted:
                    rows.append(changes.pop(identity, row))
            rows.extend(changes.values())
            value[kind] = rows
        return value, True

    def detached(self):
        """Freeze the current overlay while leaving its immutable history cold."""
        value = copy.copy(self)
        value.reference = copy.deepcopy(self.reference)
        value.current = copy.deepcopy(self.current)
        value.admitted = {kind: set(identities) for kind, identities in self.admitted.items()}
        value.usage_prefix = None
        value._usage_stage = None
        value._staged_retired = None
        value._legacy_read = None
        if self.reference.get('executionProjection') == 3 and value._expected_generation is None:
            from . import execution_store
            try:
                value._expected_generation = execution_store.current_generation(
                    self.db, self.reference, owner=self.owner
                )
            except ValueError:
                pass
        return value

    def expose(self):
        """Transfer to the ordinary complete mutable contract without losing aliases."""
        return self._complete()

    def stage(self):
        """Project resident records; immutable historical pages are not revisited."""
        from . import execution_store
        from .session_projection import accounting_projection, _stored_nodes
        from .execution_usage_prefix import preserves_contribution, Rebuild
        preserves_usage = self.usage_prefix is not None
        original_reference = self.reference
        reference = original_reference
        want_v3 = execution_store.use_sqlite_execution()
        used_savepoint = False
        if want_v3 or reference.get('executionProjection') == 3:
            # Ensure an enclosing outer transaction exists before SAVEPOINT so
            # RELEASE SAVEPOINT never acts as an early top-level COMMIT before
            # state_records.save() and service._save()'s own commit boundary.
            if not self.db.in_transaction:
                self.db.execute('BEGIN')
            self.db.execute('SAVEPOINT v3_stage')
            used_savepoint = True
        try:
            if reference.get('executionProjection') not in KEYED_PROJECTIONS:
                from .session_projection import stored_execution
                tree = stored_execution(self._stored(detach=False))
                if want_v3:
                    try:
                        reference = execution_store.import_tree(self.db, self.owner, tree)
                    except ValueError:
                        reference = records.import_tree(self.db, self.owner, tree, _force_v2=True)
                else:
                    reference = records.import_tree(self.db, self.owner, tree)
            elif want_v3 and reference.get('executionProjection') == 2:
                # Preserve exact existing v2 ordinals and next counters on migration;
                # keep v2 cleanly if any historical record embeds a $resource pointer.
                try:
                    reference = execution_store.import_v2(self.db, self.owner, reference)
                except ValueError:
                    pass
            changes = {kind: {identity: None for identity in self.admitted[kind]
                              - {records.key(kind, row) for row in self.current[kind]}}
                       for kind in records.COLLECTIONS}
            for row in self.current['retiredUsageNodes']:
                changes['retiredUsageNodes'][records.key('retiredUsageNodes', row)] = row
            turns = {row['id'] for row in self.current['turns']}
            for row in self.current['turns']:
                changes['turns'][records.key('turns', row)] = (
                    row if not row.get('nativeHistory') and not row.get('canonicalHistory') else None)
                if not records.is_active(row) and changes['turns'][records.key('turns', row)] is None:
                    preserves_usage = False
            projected_retired = {}
            dropped_llm = False
            for row in self.current['nodes']:
                turn = row.get('turnId')
                if turn and turn not in turns and records.read_record(
                        self.db, reference, 'turns', records.key('turns', {'id': turn}), owner=self.owner) is not None:
                    turns.add(turn)
                receipts = {}
                if row.get('kind') in {'llm', 'worker'}:
                    identity = records.key('retiredUsageNodes', row)
                    prior = changes['retiredUsageNodes'].get(identity)
                    if identity not in changes['retiredUsageNodes']:
                        prior = records.read_record(self.db, reference, 'retiredUsageNodes', identity, owner=self.owner)
                    projected = accounting_projection({'retiredUsageNodes': [prior] if prior is not None else [],
                                                        'nodes': [row]})
                    if projected:
                        receipt = projected[0]
                        changes['retiredUsageNodes'][identity] = receipt
                        projected_retired[identity] = receipt
                        receipts[(receipt.get('sessionId'), receipt['id'])] = receipt
                nodes = _stored_nodes([row], turns, receipts)
                if not nodes and row.get('kind') == 'llm':
                    dropped_llm = True
                changes['nodes'][records.key('nodes', row)] = nodes[0] if nodes else None
                if preserves_usage and not records.is_active(row):
                    try:
                        preserves_usage = preserves_contribution(row, nodes[0] if nodes else None)
                    except Rebuild:
                        preserves_usage = False
            fields = {name: value for name, value in self.current.items() if name not in {*records.COLLECTIONS, 'plan'}}
            try:
                selected = records.replace_records(self.db, reference, changes, fields=fields, owner=self.owner)
            except ValueError as exc:
                if reference.get('executionProjection') != 3 or '$resource' not in str(exc):
                    raise
                # A newly staged mutation embedded a $resource pointer. Roll back
                # speculative v3 SQLite writes and persist the exact same mutation
                # cleanly in v2 so the session never becomes unsaveable.
                if used_savepoint:
                    self.db.execute('ROLLBACK TO SAVEPOINT v3_stage')
                    self.db.execute('RELEASE SAVEPOINT v3_stage')
                    used_savepoint = False
                if original_reference.get('executionProjection') == 2:
                    v2_ref = original_reference
                else:
                    from .session_projection import stored_execution
                    v2_ref = records.import_tree(
                        self.db, self.owner, stored_execution(self._stored(detach=False)), _force_v2=True
                    )
                selected = records.replace_records(self.db, v2_ref, changes, fields=fields, owner=self.owner)
            if dropped_llm and 'aggregateUsage' in fields:
                from .execution import rollup
                stored_nodes = records.read_collection(self.db, selected, 'nodes', owner=self.owner)
                fields = {**fields, 'aggregateUsage': rollup([r for r in stored_nodes if r.get('kind') == 'llm'])}
                selected = records.replace_records(
                    self.db,
                    selected,
                    {kind: {} for kind in records.COLLECTIONS},
                    fields=fields,
                    owner=self.owner,
                )
            if used_savepoint:
                self.db.execute('RELEASE SAVEPOINT v3_stage')
                used_savepoint = False
        except BaseException:
            if used_savepoint:
                self.db.execute('ROLLBACK TO SAVEPOINT v3_stage')
                self.db.execute('RELEASE SAVEPOINT v3_stage')
            raise
        self._usage_stage = (selected, preserves_usage)
        self._staged_retired = (selected, projected_retired) if projected_retired else None
        return selected

    def committed(self, reference):
        self.reference = copy.deepcopy(reference)
        staged_retired = (
            self._staged_retired[1]
            if self._staged_retired is not None and self._staged_retired[0] == reference
            else None
        )
        self._staged_retired = None
        # Named canonical writers borrow this whole working set synchronously.
        # If a caller retains any nested alias, keep that exact graph resident.
        # No guessed revision/dirty bit replaces fresh projection of that graph.
        from .cold_display import exclusively_owned
        holder = {'current': self.current}
        self.current = None
        try:
            exclusive = exclusively_owned(holder, 'current')
        finally:
            self.current = holder['current']
        if exclusive:
            if staged_retired:
                reconciled = []
                for row in self.current['retiredUsageNodes']:
                    identity = records.key('retiredUsageNodes', row)
                    if identity in staged_retired:
                        updated = staged_retired[identity]
                        if updated is not None:
                            reconciled.append(updated)
                    else:
                        reconciled.append(row)
                self.current['retiredUsageNodes'] = reconciled
            if self._usage_stage != (reference, True):
                self.usage_prefix = None
            if self.usage_prefix is not None:
                from .execution_usage_prefix import Rebuild
                try:
                    self.usage_prefix.retired(self.current)
                except Rebuild:
                    self.usage_prefix = None
            for kind in records.COLLECTIONS:
                self.current[kind] = [row for row in self.current[kind] if records.is_active(row)]
        self.admitted = {kind: {records.key(kind, row) for row in self.current[kind]}
                         for kind in records.COLLECTIONS}
        self._usage_stage = None


@dataclass
class PendingExecution:
    owner: WorkingExecution
    reference: dict

    def committed(self, session):
        from .cold_display import MARKER
        if (getattr(session, '_working_execution', None) is self.owner
                and not dict.__contains__(session, 'execution') and _owner(session) == self.owner.owner):
            dict.setdefault(session, MARKER, {})['execution'] = copy.deepcopy(self.reference)
            self.owner.committed(self.reference)


def working(session, *, _legacy=None):
    """Acquire only at an unexposed ColdRecord boundary; plain callers stay plain."""
    from .cold_display import ColdRecord, MARKER
    if not isinstance(session, ColdRecord) or dict.__contains__(session, 'execution'):
        return None
    reference = dict.get(session, MARKER, {}).get('execution')
    if not reference:
        return None
    owner = getattr(session, '_working_execution', None)
    if owner is None or owner.owner != _owner(session):
        try:
            owner = session._working_execution = WorkingExecution(session, reference, legacy=_legacy)
        except LegacyExecution:
            session['execution']  # Transfer the exact old mutable representation.
            return None
    return owner


@contextmanager
def native_refresh(session):
    """Share one verified v1 read through synchronous native merge/publication.

    The caller holds the session writer lock and must not await in this scope.
    No historical read binding survives the operation or enters detached views.
    Durable selection still changes only after the existing successful commit.
    """
    from .cold_display import ColdRecord, MARKER
    reference = (dict.get(session, MARKER, {}).get('execution')
                 if isinstance(session, ColdRecord) and not dict.__contains__(session, 'execution') else None)
    if reference is None or reference.get('executionProjection') != 1:
        yield
        return
    value = _stored(session.db, reference)
    owner = working(session, _legacy=value)
    if owner is None:
        yield
        return
    previous = owner._legacy_read
    owner._legacy_read = (copy.deepcopy(reference), value)
    try:
        yield
    finally:
        owner._legacy_read = previous


def current(session):
    owner = working(session)
    return owner.current if owner is not None else session.get('execution', {})


def exact(session, kind, value):
    owner = working(session)
    wanted = value.get('id') if owner is None and type(value) is dict else None
    identity = records.key(kind, value)
    if owner is not None:
        return owner.record(kind, identity)
    rows = session.get('execution', {}).get(kind, [])
    if type(kind) is str and kind in ('nodes', 'turns') and type(wanted) is str:
        # These keys encode only the ID. Keep the ordered, borrowed-row lookup
        # without JSON-encoding every ordinary row; other values retain validation.
        for row in rows:
            if type(row) is dict and type(row.get('id')) is str and row['id']:
                if row['id'] == wanted:
                    return row
            elif records.key(kind, row) == identity:
                return row
        return None
    return next((row for row in rows
                 if records.key(kind, row) == identity), None)


def turns_for_inputs(session, identities):
    """All exact input aliases, including inactive historical display turns.

    This compatibility join reads only turn records. An input ID need not equal
    a display-turn ID, and one input may have several retained display turns.
    """
    if not identities:
        return []
    owner = working(session)
    if owner is None:
        return [row for row in session.get('execution', {}).get('turns', [])
                if row.get('inputId', row['id']) in identities]
    rows = (records.read_collection(owner.db, owner.reference, 'turns', owner=owner.owner)
            if owner.reference.get('executionProjection') in KEYED_PROJECTIONS else _stored(owner.db, owner.reference).get('turns', []))
    current = {records.key('turns', row): row for row in owner.current['turns']}
    result, seen = [], set()
    for stored in rows:
        identity = records.key('turns', stored)
        if identity in owner.admitted['turns'] and identity not in current:
            continue
        row = current.get(identity, stored)
        seen.add(identity)
        if row.get('inputId', row['id']) in identities:
            if identity not in current:
                owner.current['turns'].append(row)
                owner.admitted['turns'].add(identity)
            result.append(row)
    result.extend(row for identity, row in current.items() if identity not in seen
                  and row.get('inputId', row['id']) in identities)
    return result


def recent_turns(session, limit=80):
    """Bounded ordered input for duration hints, with current replacements."""
    owner = working(session)
    if owner is None:
        return session.get('execution', {}).get('turns', [])[-limit:]
    if owner.reference.get('executionProjection') not in KEYED_PROJECTIONS:
        return owner.snapshot().get('turns', [])[-limit:]
    current = {records.key('turns', row): row for row in owner.current['turns']}
    deleted = owner.admitted['turns'] - current.keys()
    metadata = records.selection_metadata(owner.db, owner.reference, 'turns', owner=owner.owner)
    start = max(0, metadata['count'] - limit - len(deleted))
    selected = []
    for position in range(start, metadata['count'], records.PAGE_ROWS):
        entries = records.read_window(owner.db, owner.reference, 'turns', start=position,
                                      limit=min(records.PAGE_ROWS, metadata['count'] - position), owner=owner.owner)['rows']
        for entry in entries:
            identity = records.key('turns', entry['value'])
            if identity not in deleted:
                selected.append(current.get(identity, entry['value']))
    for identity, row in current.items():
        if records.read_entry(owner.db, owner.reference, 'turns', identity, owner=owner.owner) is None:
            selected.append(row)
    return selected[-limit:]


def snapshot(session):
    owner = working(session)
    return owner.snapshot() if owner is not None else copy.deepcopy(session.get('execution', {}))


def readonly(session):
    """Complete nonmutating consumer; ordinary mutable callers keep their form."""
    from .cold_display import ColdRecord, MARKER
    if isinstance(session, ColdRecord) and not dict.__contains__(session, 'execution'):
        owner = getattr(session, '_working_execution', None)
        if owner is not None:
            return owner.snapshot()
        reference = dict.get(session, MARKER, {}).get('execution')
        if reference is None:
            return {}
        return _stored(session.db, reference, expected_generation=getattr(session, '_sqlite_generation', None))
    return session.get('execution', {})


def counts(session) -> tuple[int, int]:
    """Return ``(node_count, turn_count)`` without hydrating a cold ColdRecord."""
    from .cold_display import ColdRecord, MARKER
    if not isinstance(session, ColdRecord) or dict.__contains__(session, 'execution'):
        tree = dict.get(session, 'execution') or {}
        return len(tree.get('nodes', ())), len(tree.get('turns', ()))
    owner = getattr(session, '_working_execution', None)
    if owner is not None:
        if owner.reference.get('executionProjection') == 3:
            from . import execution_store
            base_nodes, base_turns = execution_store.row_counts(
                owner.db, owner.reference, owner=owner.owner,
                expected_generation=owner._expected_generation,
            )
            deltas = []
            for kind, base in (('nodes', base_nodes), ('turns', base_turns)):
                current_ids = {records.key(kind, row) for row in owner.current[kind]}
                # Count every resident row absent from SQLite (including admitted
                # display-only rows like active canonicalHistory nodes) minus rows
                # admitted from SQLite that were removed from owner.current.
                added = sum(
                    1 for identity in current_ids
                    if records.read_entry(owner.db, owner.reference, kind, identity, owner=owner.owner) is None
                )
                removed = sum(
                    1 for identity in owner.admitted[kind] - current_ids
                    if records.read_entry(owner.db, owner.reference, kind, identity, owner=owner.owner) is not None
                )
                deltas.append(base + added - removed)
            return deltas[0], deltas[1]
        snap = owner.snapshot()
        return len(snap.get('nodes', ())), len(snap.get('turns', ()))
    reference = dict.get(session, MARKER, {}).get('execution')
    if reference is None:
        return 0, 0
    if reference.get('executionProjection') == 3:
        from . import execution_store
        return execution_store.row_counts(
            session.db, reference, owner=_owner(session),
            expected_generation=getattr(session, '_sqlite_generation', None),
        )
    tree = _stored(session.db, reference, expected_generation=getattr(session, '_sqlite_generation', None))
    return len(tree.get('nodes', ())), len(tree.get('turns', ()))


def has_running_turn(session) -> bool:
    """Return True if any execution turn has phase == 'running', without hydrating cold records."""
    from .cold_display import ColdRecord, MARKER
    if not isinstance(session, ColdRecord) or dict.__contains__(session, 'execution'):
        tree = dict.get(session, 'execution') or {}
        return any(turn.get('phase') == 'running' for turn in tree.get('turns', ()))
    owner = getattr(session, '_working_execution', None)
    reference = owner.reference if owner is not None else dict.get(session, MARKER, {}).get('execution')
    expected_gen = (
        owner._expected_generation
        if owner is not None
        else getattr(session, '_sqlite_generation', None)
    )
    if reference and reference.get('executionProjection') == 3 and expected_gen is not None:
        from . import execution_store
        # Enforce the detached generation fence before any v3 shortcut so stale
        # detached snapshots fail closed consistently with readonly() and counts().
        execution_store.current_reference(
            owner.db if owner is not None else session.db,
            reference,
            owner=owner.owner if owner is not None else _owner(session),
            expected_generation=expected_gen,
        )
    if owner is not None:
        return any(turn.get('phase') == 'running' for turn in owner.current.get('turns', ()))
    if not reference:
        return False
    if reference.get('pendingWork') is False:
        return False
    if reference.get('executionProjection') in KEYED_PROJECTIONS:
        active = records.read_active(session.db, reference, owner=_owner(session))
        return any(turn.get('phase') == 'running' for turn in active.get('turns', ()))
    tree = _stored(session.db, reference, expected_generation=expected_gen)
    return any(turn.get('phase') == 'running' for turn in tree.get('turns', ()))


def refresh_usage(session):
    """Continue exact ordered totals, rebuilding for earlier/unsupported edits."""
    from .execution import refresh_usage as refresh, _reduce_usage
    from .execution_usage_prefix import UsagePrefix, Rebuild
    owner = working(session)
    if owner is None:
        return refresh(session.get('execution', {}))
    if owner.usage_prefix is not None:
        try:
            owner.usage_prefix.refresh(owner)
            return
        except Rebuild:
            owner.usage_prefix = None
    value, indexed = owner.usage_input()
    def identity(kind, row):
        return row['id'] if indexed else records.key(kind, row)
    before = {kind: {identity(kind, row): (row.get('turnId'), row.get('aggregateUsage'))
                     for row in value.get(kind, [])} for kind in ('nodes', 'turns')}
    groups = _reduce_usage(value)
    owner.current['aggregateUsage'] = value['aggregateUsage']
    for kind in ('nodes', 'turns'):
        resident = {identity(kind, row) for row in owner.current[kind]}
        for row in value[kind]:
            row_id = identity(kind, row)
            prior_turn, prior_usage = before[kind][row_id]
            # Canonical host placements intentionally do not persist display
            # aggregates. Rebuilding that disposable field must not promote all
            # completed placements into the mutable working set.
            usage_owned = kind == 'turns' or not any(row.get(flag) for flag in (
                'liveObservation', 'canonicalHistory', 'nativeHistory'))
            changed = prior_turn != row.get('turnId') or usage_owned and prior_usage != row.get('aggregateUsage')
            if row_id not in resident and changed:
                record_key = records.key(kind, row)
                if indexed:
                    full = owner.record(kind, record_key)
                    if full is None:
                        raise ValueError('A changed historical execution record is unavailable.')
                    if prior_turn != row.get('turnId'):
                        full['turnId'] = row['turnId']
                    if prior_usage != row.get('aggregateUsage'):
                        full['aggregateUsage'] = row['aggregateUsage']
                else:
                    owner.current[kind].append(row)
                    owner.admitted[kind].add(record_key)
    if indexed:
        try:
            owner.usage_prefix = UsagePrefix.build(owner, value, groups)
        except Rebuild:
            owner.usage_prefix = None
