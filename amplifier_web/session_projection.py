"""Persist Unified's presentation beside, never instead of, shared transcripts."""
import json
import copy
import hashlib
import uuid
from pathlib import Path

from .host.storage import SessionStore

_VIEW_WITNESS_MAX = 512
_VIEW_WITNESS: dict[tuple[int, str], tuple[int, int, int, bytes]] = {}
RECENT_RESIDENT_GENERATIONS = 8
MAX_PERSISTED_RUNTIME_EVENTS = 32
_PERSISTED_RUNTIME_EVENT_TYPES = frozenset({'runtime.error', 'runtime.ended', 'runtime.bridge'})


def compact_generation_event(event):
    """Return a digest-bound copy of a generation event without duplicate prose bodies.

    Replaces multi-kilobyte ``text`` and ``nativeTerminal.nativeText`` strings with
    exact SHA-256 ``textDigest`` / ``nativeTextDigest`` fields while preserving
    fail-closed verification for ``message_interactions.matches_native_terminal``.
    """
    if not isinstance(event, dict):
        return event
    has_text = 'text' in event
    anchor = event.get('nativeTerminal')
    has_native_text = isinstance(anchor, dict) and 'nativeText' in anchor
    if not has_text and not has_native_text:
        return event
    from amplifier_operations.coordination import fingerprint
    compact = {k: v for k, v in event.items() if k != 'text'}
    if has_text:
        raw_text = event['text']
        compact['textDigest'] = fingerprint(raw_text) if isinstance(raw_text, str) else None
    if has_native_text:
        compact_anchor = {k: v for k, v in anchor.items() if k != 'nativeText'}
        raw_native = anchor['nativeText']
        if isinstance(raw_native, str):
            compact_anchor['nativeTextDigest'] = fingerprint(raw_native)
        else:
            compact_anchor.pop('nativeTextDigest', None)
        compact['nativeTerminal'] = compact_anchor
    return compact


def compact_resident_generations(
    generations: list, *, session_id: str | None = None, keep_recent: int = RECENT_RESIDENT_GENERATIONS,
) -> list:
    """Keep the latest ``keep_recent`` root finished generations uncompacted in RAM; compact earlier/child entries."""
    kept = 0
    for idx in range(len(generations) - 1, -1, -1):
        row = generations[idx]
        if not isinstance(row, dict):
            continue
        is_root = (
            session_id is None
            or (
                row.get('sessionId', session_id) == session_id
                and row.get('rootSessionId', session_id) == session_id
            )
        )
        if row.get('event') == 'generation.finished' and is_root and kept < keep_recent:
            kept += 1
            continue
        generations[idx] = compact_generation_event(row)
    return generations


def generation_response_text(session: dict, event: dict):
    """Return the exact completion text for a generation event.

    Uses ``event['text']`` when still resident; otherwise recovers the authoritative
    assistant message(s) from ``session['messages']`` verified against ``event['textDigest']``.
    """
    if isinstance(event.get('text'), str):
        return event['text']
    expected_digest = event.get('textDigest') if isinstance(event.get('textDigest'), str) else None
    gen_id = event.get('generation_id')
    if expected_digest is None or not isinstance(gen_id, str) or not gen_id or not isinstance(session, dict):
        return event.get('text')
    messages = session.get('messages')
    if not isinstance(messages, list):
        return event.get('text')
    from amplifier_operations.coordination import fingerprint
    candidates: list[str] = []
    refs = event.get('finalMessageRefs')
    if isinstance(refs, dict) and refs.get('version') == 1 and refs.get('generationId') == gen_id:
        sequences = refs.get('sequences')
        if isinstance(sequences, list) and sequences and all(type(s) is int for s in sequences):
            by_seq: dict[int, str] = {}
            for row in messages:
                if not isinstance(row, dict) or row.get('role') != 'assistant' or row.get('generationId') != gen_id:
                    continue
                receipt = row.get('runtimeMessage')
                seq = receipt.get('sequence') if isinstance(receipt, dict) else None
                if type(seq) is int and isinstance(row.get('text'), str):
                    by_seq[seq] = row['text']
            parts = [by_seq[seq] for seq in sequences if seq in by_seq]
            if len(parts) == len(sequences):
                candidates.append(''.join(parts))
                if len(parts) > 1:
                    candidates.append('\n\n'.join(parts))
                    candidates.append('\n'.join(parts))
    gen_texts = [
        row['text'] for row in messages
        if isinstance(row, dict) and row.get('role') == 'assistant'
        and row.get('generationId') == gen_id and isinstance(row.get('text'), str)
    ]
    if gen_texts:
        candidates.append(gen_texts[-1])
        if len(gen_texts) > 1:
            candidates.append(''.join(gen_texts))
            candidates.append('\n\n'.join(gen_texts))
            candidates.append('\n'.join(gen_texts))
    for text in candidates:
        if fingerprint(text) == expected_digest:
            return text
    if expected_digest == fingerprint(''):
        return ''
    return event.get('text')


def is_persisted_runtime_event(event) -> bool:
    """True for fault/lifecycle/tool-error events that belong in persisted ``runtimeEvents``."""
    if not isinstance(event, dict):
        return False
    kind = event.get('type')
    if kind in _PERSISTED_RUNTIME_EVENT_TYPES:
        return True
    return kind == 'runtime.tool' and event.get('phase') == 'error'


def compact_persisted_runtime_events(events: list) -> list:
    """Filter ``runtimeEvents`` to fault/lifecycle entries capped at ``MAX_PERSISTED_RUNTIME_EVENTS``."""
    return [row for row in events if is_persisted_runtime_event(row)][-MAX_PERSISTED_RUNTIME_EVENTS:]


PERSISTED_TASK_CHANGES_LIMIT = 64
PERSISTED_TASK_CORRECTIONS_LIMIT = 16
PERSISTED_TASK_CORRECTIONS_MAX_BYTES = 16 * 1024
_PERSISTED_CHANGE_VALUE_KEYS = frozenset({'status', 'blockProvenance'})


def compact_preserved(preserved):
    """Replace unbounded ``preserved.messageIds`` lists with bounded count + digest provenance."""
    if not isinstance(preserved, dict):
        return preserved
    message_ids = preserved.get('messageIds')
    if not isinstance(message_ids, list):
        return preserved
    out = {k: v for k, v in preserved.items() if k != 'messageIds'}
    out['messageCount'] = len(message_ids)
    out['messageDigest'] = hashlib.sha256(json.dumps(message_ids, sort_keys=True).encode()).hexdigest()
    return out


def compact_worktree_handoff(receipt):
    """Compact legacy ``preserved.messageIds`` inside one worktree handoff receipt."""
    if not isinstance(receipt, dict):
        return receipt
    preserved = receipt.get('preserved')
    if isinstance(preserved, dict) and isinstance(preserved.get('messageIds'), list):
        return {**receipt, 'preserved': compact_preserved(preserved)}
    return receipt


def compact_worktree_inspection(inspection):
    """Strip duplicated ``handoffs`` list from persisted ``worktreeInspection``."""
    if not isinstance(inspection, dict) or 'handoffs' not in inspection:
        return inspection
    return {k: v for k, v in inspection.items() if k != 'handoffs'}


def _slim_task_change(row):
    if not isinstance(row, dict):
        return row
    fields = row.get('fields')
    if not isinstance(fields, dict):
        return row
    slim_fields = {k: (v if k in _PERSISTED_CHANGE_VALUE_KEYS else True) for k, v in fields.items()}
    return {**row, 'fields': slim_fields}


def _compact_task_changes(task: dict, out: dict) -> None:
    changes = task.get('changes')
    if not isinstance(changes, list):
        if 'changes' in task:
            out['changes'] = changes
        return
    prior_count = task.get('changeCount')
    has_prior = type(prior_count) is int and prior_count >= 0
    out['changeCount'] = max(prior_count, len(changes)) if has_prior else len(changes)
    # Legacy blocked tasks without typed blockProvenance walk full change history in task_binding.
    preserve_all = task.get('status') == 'blocked' and task.get('blockProvenance') is None
    kept = changes if preserve_all else changes[-PERSISTED_TASK_CHANGES_LIMIT:]
    out['changes'] = [_slim_task_change(row) for row in kept]


def _compact_task_corrections(task: dict, out: dict) -> None:
    corrections = task.get('corrections')
    if not isinstance(corrections, list):
        if 'corrections' in task:
            out['corrections'] = corrections
        return
    prior_count = task.get('correctionCount')
    has_prior = type(prior_count) is int and prior_count >= 0
    total_count = max(prior_count, len(corrections)) if has_prior else len(corrections)
    # Inspect only the bounded tail so million-entry synthetic lists stay O(1).
    tail = corrections[-PERSISTED_TASK_CORRECTIONS_LIMIT:]
    tail_sizes = [len(json.dumps(item, ensure_ascii=False, separators=(',', ':')).encode('utf-8')) for item in tail]
    fits_all = (
        len(corrections) <= PERSISTED_TASK_CORRECTIONS_LIMIT
        and not task.get('correctionsTruncated')
        and sum(tail_sizes) <= PERSISTED_TASK_CORRECTIONS_MAX_BYTES
    )
    if fits_all:
        out['corrections'] = corrections
        return
    kept_reversed = []
    used_bytes = 2  # JSON array brackets
    for item, item_bytes in zip(reversed(tail), reversed(tail_sizes)):
        extra = item_bytes + (1 if kept_reversed else 0)
        if used_bytes + extra > PERSISTED_TASK_CORRECTIONS_MAX_BYTES:
            break
        kept_reversed.append(item)
        used_bytes += extra
    kept_reversed.reverse()
    out['corrections'] = kept_reversed
    out['correctionCount'] = total_count
    out['correctionsTruncated'] = True
    rev_seen: list[int] = []
    existing_revs = task.get('correctionRevisions')
    if isinstance(existing_revs, list):
        rev_seen.extend(rev for rev in existing_revs if type(rev) is int)
    rev_seen.extend(
        row['revision']
        for row in corrections[-PERSISTED_TASK_CHANGES_LIMIT:]
        if isinstance(row, dict) and type(row.get('revision')) is int
    )
    if rev_seen:
        out['correctionRevisions'] = list(dict.fromkeys(rev_seen))[-PERSISTED_TASK_CHANGES_LIMIT:]


def compact_persisted_task(task):
    """Compact mirrored host ``task`` cache for persistence; canonical authority stays in control-state.json."""
    if not isinstance(task, dict) or not task:
        return task
    out = {k: v for k, v in task.items() if k not in {'goalState', 'originalObjective', 'changes', 'corrections'}}
    if isinstance(task.get('originalObjective'), str):
        out['originalObjectiveAvailable'] = True
    _compact_task_changes(task, out)
    _compact_task_corrections(task, out)
    return out


def compact_persisted_runtime_control(control):
    """Compact persisted ``state_records(kind='runtime')`` payloads without mutating in-memory state."""
    if not isinstance(control, dict):
        return control
    task_get = control.get('task.get')
    if not isinstance(task_get, dict):
        return control
    tg = dict(task_get)
    history = tg.pop('history', None)
    if isinstance(history, list):
        prior_hist = tg.get('historyCount')
        has_prior = type(prior_hist) is int and prior_hist >= 0
        tg['historyCount'] = max(prior_hist, len(history)) if has_prior else len(history)
    if isinstance(tg.get('task'), dict):
        tg['task'] = compact_persisted_task(tg['task'])
    return {**control, 'task.get': tg}


def _view_digest(text: str) -> bytes:
    return hashlib.blake2b(text.encode('utf-8'), digest_size=16).digest()


def _record_view_witness(cache: dict[str, str], path: Path, text: str) -> None:
    key = (id(cache), str(path))
    try:
        st = path.stat()
    except OSError:
        _VIEW_WITNESS.pop(key, None)
        return
    if len(_VIEW_WITNESS) >= _VIEW_WITNESS_MAX:
        _VIEW_WITNESS.pop(next(iter(_VIEW_WITNESS)), None)
    _VIEW_WITNESS[key] = (st.st_ino, st.st_mtime_ns, st.st_size, _view_digest(text))


def _verified_prior_view_text(path: Path, cache: dict[str, str]):
    path_key = str(path)
    cached = cache.get(path_key)
    witness = _VIEW_WITNESS.get((id(cache), path_key))
    if cached is not None and witness is not None:
        try:
            st = path.stat()
            if (st.st_ino, st.st_mtime_ns, st.st_size) == witness[:3] and _view_digest(cached) == witness[3]:
                return cached
        except FileNotFoundError:
            return None
    try:
        return path.read_text(encoding='utf-8')
    except FileNotFoundError:
        return None


def view_path(home, session):
    if session.get('externalAgent'):
        identity = hashlib.sha256(session['id'].encode()).hexdigest()
        return Path(home) / 'external-conversations' / identity / 'view.json'
    store = SessionStore.for_app(home, session['workspace'])
    return store.directory(session.get('runtimeSessionId') or session['id']) / 'unified' / 'view.json'


def _provenance_from_directory(db, identity):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='history_local_rows'").fetchone():
        return None
    found = db.execute('SELECT summary FROM history_local_rows WHERE id=?', (identity,)).fetchone()
    if not found or not isinstance(found[0], str):
        return None
    try:
        decoded = json.loads(found[0])
    except ValueError:
        return None
    if not isinstance(decoded, dict):
        return None
    saved = decoded.get('handoffProvenance')
    from .session_navigation import valid_handoff_provenance
    return saved if valid_handoff_provenance(saved) else None


def _provenance_from_handoff(db, identity, handoff):
    from .session_navigation import valid_token
    if not isinstance(handoff, dict) or not all(valid_token(handoff.get(k)) for k in ('sessionId', 'requestId', 'createCommandId')):
        return None
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='new_chat_handoffs'").fetchone():
        return None
    record = db.execute("SELECT id, source, value FROM new_chat_handoffs WHERE id=?", (handoff['requestId'],)).fetchone()
    if not record:
        return None
    try:
        row = json.loads(record[2])
    except (TypeError, ValueError):
        return None
    if (not isinstance(row, dict) or record[0] != row.get('requestId') or record[1] != row.get('sourceSessionId')
            or row.get('sourceSessionId') != handoff['sessionId'] or row.get('targetSessionId') != identity
            or identity == handoff['sessionId'] or row.get('creation') == 'not_started'
            or row.get('createCommandId') != handoff['createCommandId'] or row.get('mode') != 'full'):
        return None
    from .new_chat_handoffs import NewChatHandoffs
    return NewChatHandoffs.provenance(row)


def _backfill_handoff_provenance(session, db):
    """Populate missing handoffProvenance for pre-upgrade roots without mutating blobs."""
    from .session_navigation import valid_handoff_provenance
    if not isinstance(session, dict) or not db or valid_handoff_provenance(session.get('handoffProvenance')):
        return
    identity = session.get('id')
    if not isinstance(identity, str) or not identity:
        return
    provenance = _provenance_from_directory(db, identity) or _provenance_from_handoff(db, identity, session.get('handoffOrigin'))
    if provenance is not None:
        session['handoffProvenance'] = provenance


def _backfill_scheduled_agent_created(session):
    """Mark pre-upgrade scheduled roots agentCreated on hydration without mutating blobs."""
    from .session_navigation import is_top_level, valid_scheduled_origin
    if (isinstance(session, dict) and session.get('agentCreated') is not True
            and is_top_level(session)
            and valid_scheduled_origin(session.get('scheduledOrigin'), session.get('id'))):
        session['agentCreated'] = True


def hydrate(home, state, db, *, file_reader=None):
    from .cold_display import ColdRecord, MARKER
    canvas = state.get('canvas', {})
    reference = canvas.pop('$body', None)
    if reference and not canvas.get('contentResource'):
        from .canvas_library import restore_body
        canvas['contentResource'] = reference
        # Global legacy snapshots kept small document bodies inline. Preserve
        # that contract; explicitly compact large documents stay indirect.
        restore_body(canvas, db, inline_documents=True)
    for index, session in enumerate(state.get('sessions', [])):
        if session.pop('$native', False):
            session.update(workers=[], approvals=[], status='idle', historyLoaded=False, historyLoading=False)
            if 'messages' not in session.get(MARKER, {}):
                session['messages'] = []
            _backfill_handoff_provenance(session, db)
            _backfill_scheduled_agent_created(session)
            state['sessions'][index] = ColdRecord(session, db)
            continue
        if not session.get('$view'):
            _backfill_handoff_provenance(session, db)
            _backfill_scheduled_agent_created(session)
            state['sessions'][index] = ColdRecord(session, db)
            continue
        path = view_path(home, session)
        # Fail visibly rather than silently replacing lost chat history.
        if session.get('$viewPayload'):
            from .cold_display import load
            value = load(db, session['$viewPayload'])
        else:
            value = json.loads(file_reader(path) if file_reader else path.read_text(encoding='utf-8'))
        if value.get('id') != session['id'] or not (isinstance(value.get('messages'), list)
                or isinstance(value.get(MARKER, {}).get('messages'), dict)):
            raise ValueError('A saved conversation view is invalid; its files were preserved.')
        if value.get('nativeProject'):
            # Reconcile older UI copies with the current display policy on open,
            # even when the canonical transcript has not changed since restart.
            value['historyLoaded'] = False
        _backfill_handoff_provenance(value, db)
        _backfill_scheduled_agent_created(value)
        state['sessions'][index] = ColdRecord(value, db)
    state['runtimeControl'] = {identity: ColdRecord(value, db)
                               for identity, value in state.get('runtimeControl', {}).items()}


def migrate(home, state):
    """Migrate legacy roots and children once, without overwriting shared files."""
    workspaces = {s.get('runtimeSessionId') or s['id']: s['workspace'] for s in state.get('sessions', [])}
    for path in (Path(home) / 'sessions').glob('*/checkpoint.json'):
        payload = json.loads(path.read_text(encoding='utf-8'))
        meta = payload.get('metadata', {})
        workspace = meta.get('working_dir') or meta.get('workspace') or workspaces.get(path.parent.name) or workspaces.get(meta.get('parent_id'))
        if workspace:
            SessionStore.for_app(home, workspace)._migrate(path.parent.name)


# Admission accounting must survive even when display observations are rebuilt
# from native events. Keep metadata in the existing accounting projection only;
# never persist action bodies or lazy event-file references here.
ACCOUNTING_FIELDS = {'id', 'revision', 'producerId', 'budgetRevision', 'admittedAt',
    'parentId', 'turnId', 'admissionInputId', 'generationId', 'purpose', 'sessionId', 'rootSessionId', 'kind', 'phase', 'provider',
    'model', 'startedAt', 'endedAt', 'usage', 'lifecycle', 'failure', 'modelOutcome', 'runId',
    'assignmentId', 'assignmentRevision', 'assignmentReservation'}
ACCOUNTING_USAGE_FIELDS = {'inputTokens', 'outputTokens', 'totalTokens',
    'cacheReadTokens', 'cacheWriteTokens', 'reasoningTokens', 'grossInputTokens',
    'grossTotalTokens', 'costUsd', 'costType', 'costSource', 'costUnavailableReason',
    'voiceSeconds', 'usageFinalized'}


def is_accounting_usage_value(name, amount) -> bool:
    if name == 'usageFinalized':
        return type(amount) is bool
    return name in ACCOUNTING_USAGE_FIELDS and type(amount) in (str, int, float)


def _accounting_copy(value):
    """Detach simple receipts without invoking deepcopy for every scalar.

    Exact builtins only: custom mappings, keys and values retain their existing
    deepcopy hooks and nested containers retain deep isolation.
    """
    scalar_types = (str, int, float, bool, type(None))
    if type(value) in scalar_types:
        return value
    if type(value) is dict and all(type(key) is str and type(item) in scalar_types
                                  for key, item in value.items()):
        return value.copy()
    return copy.deepcopy(value)


def _receipt_copy(receipt):
    """Copy ordinary flat receipt fields without recursively copying scalars.

    Keep one memo for shared child dictionaries. Unusual keys/values use the
    original deepcopy contract, including hooks and deeper/cyclic structures.
    """
    scalar_types = (str, int, float, bool, type(None))
    result, children = {}, {}
    for key, value in receipt.items():
        if type(key) is not str:
            return copy.deepcopy(receipt)
        if type(value) in scalar_types:
            result[key] = value
        elif type(value) is dict and all(type(k) is str and type(v) in scalar_types
                                        for k, v in value.items()):
            if id(value) not in children:
                children[id(value)] = value.copy()
            result[key] = children[id(value)]
        else:
            return copy.deepcopy(receipt)
    return result


def accounting_projection(tree, *, _retired=None):
    scalar_types = (str, int, float, bool, type(None))
    rows = [(row, False) for row in tree.get('retiredUsageNodes', [])]
    retired_count = len(rows)
    rows.extend((row, True) for row in tree.get('nodes', [])
                if row.get('liveObservation') and row.get('kind') in {'llm', 'worker'}
                and not row.get('nativeHistory'))
    # Preserve the existing membership snapshot and live lookup order before
    # witnessing retired values: custom live hooks can edit the older receipts.
    prepared = (_retired([row for row, _ in rows[:retired_count]])
                if _retired is not None and type(tree) is dict else None)
    if prepared is not None:
        rows = rows[retired_count:]
    saved = ({(row.get('sessionId'), row['id']): row for row in prepared}
             if prepared is not None else {})
    for row, display in rows:
        if row.get('kind') not in {'llm', 'worker'} or not row.get('id'):
            continue
        key = (row.get('sessionId'), row['id'])
        prior = saved.get(key)
        if display and row.get('canonicalHistory') and (
            prior is None or row.get('rootSessionId') != prior.get('rootSessionId')
            or row.get('producerId') != prior.get('producerId')
            or row.get('revision', 0) <= prior.get('revision', 0)
        ):
            # A display row may acquire a later live observation, but a lazy
            # canonical read cannot mint admission or replace saved accounting.
            continue
        new_worker_run = (
            display
            and row.get('kind') == 'worker'
            and prior is not None
            and bool(row.get('runId'))
            and row['runId'] != prior.get('runId')
        )
        if prior and not new_worker_run and (row.get('revision', 0), bool(row.get('endedAt'))) < (prior.get('revision', 0), bool(prior.get('endedAt'))):
            continue
        # Scalar fields are already immutable. Retain deep isolation for any
        # structured/custom value, but avoid copying every primitive in every
        # saved accounting row on each publication.
        record = {}
        for field, value in row.items():
            if field not in ACCOUNTING_FIELDS:
                continue
            if field == 'modelOutcome':
                from .model_outcome import public_outcome
                record.update(public_outcome(value))
            elif field == 'usage':
                if type(value) is dict:
                    usage = {}
                    for name, amount in value.items():
                        # One scan both checks the plain-value fast path and
                        # filters it. A custom value still takes the original
                        # deepcopy-before-filter path, including its hooks.
                        if type(name) is not str or type(amount) not in scalar_types:
                            break
                        if is_accounting_usage_value(name, amount):
                            usage[name] = amount
                    else:
                        record[field] = usage
                        continue
                usage = copy.deepcopy(value)
                if isinstance(usage, dict):
                    record[field] = {
                        name: amount for name, amount in usage.items()
                        if is_accounting_usage_value(name, amount)
                    }
            else:
                record[field] = value if type(value) in scalar_types else _accounting_copy(value)
        if prior:
            for field in ('assignmentId', 'assignmentRevision', 'assignmentReservation'):
                if field in prior:
                    record[field] = _accounting_copy(prior[field])
        saved[key] = record
    return list(saved.values())


def _observed_work(row, turns, accounting):
    """Retain host placement, never a second copy of canonical action content.

    This consumes the host's execution tree, not event-file or tool-result data.
    A canonical observation alone cannot establish a turn. Exact field lookup
    still needs its separately validated canonical source and observation token.
    """
    from .tool_observations import identity
    if (row.get('liveObservation') is not True
            or row.get('canonicalHistory') or row.get('nativeHistory')
            or row.get('observation') or row.get('observationWindow')
            or row.get('association') == 'unverified'):
        return None
    if any(not isinstance(row.get(key), str) or not 0 < len(row[key]) <= 200
           for key in ('id', 'turnId', 'sessionId', 'rootSessionId')):
        return None
    if row['turnId'] not in turns:
        return None
    kind = row.get('kind')
    if kind == 'tool':
        if (not identity(row.get('toolObservationId'))
                or not isinstance(row.get('toolCallId'), str)
                or not 0 < len(row['toolCallId']) <= 200):
            return None
        result = {}
    elif kind in {'llm', 'worker'}:
        # Use the same already-owned receipt as accounting, not model payloads.
        # LLM placements require producerId from capacity admission; delegated
        # worker placements are emitted by the host without producerId and must
        # retain minimal topology/revision metadata for ownership and stale-event checks.
        receipt = accounting.get((row['sessionId'], row['id']))
        if not receipt or (kind == 'llm' and not receipt.get('producerId')):
            return None
        result = _receipt_copy(receipt)
    else:
        return None
    fields = {'id', 'parentId', 'turnId', 'admissionInputId', 'generationId', 'purpose', 'sessionId', 'rootSessionId', 'kind',
              'phase', 'label', 'tool', 'toolCallId', 'toolObservationId',
              'revision', 'startedAt', 'endedAt', 'runId', 'lifecycle', 'runtimeOwnerId'}
    result.update({key: value for key, value in row.items() if key in fields
                   and (value is None or type(value) in (bool, int, float)
                        or type(value) is str and len(value) <= 200)})
    result['liveObservation'] = True
    return result


def _stored_nodes(rows, turn_ids, receipts):
    nodes = []
    for row in rows:
        if not any(row.get(key) for key in ('nativeHistory', 'canonicalHistory', 'liveObservation')):
            nodes.append(row)  # Existing app-only data retains its original policy.
        elif (observed := _observed_work(row, turn_ids, receipts)) is not None:
            nodes.append(observed)
    return nodes


def _stored_execution_fields(tree, *, _retired=None):
    """Canonical fields and placement dependencies, before projecting nodes."""
    # execution.plan is an explicit historical reader's derived value. The
    # last live report lives separately in the existing session view, so a
    # history refresh cannot replace it or force a cold execution-body read.
    accounting = accounting_projection(tree, _retired=_retired)
    receipts = {(row.get('sessionId'), row['id']): row for row in accounting}
    turns = [row for row in tree.get('turns', []) if not any(
        row.get(key) for key in ('nativeHistory', 'canonicalHistory'))]
    turn_ids = {row['id'] for row in turns}
    return ({**{key: value for key, value in tree.items() if key not in {'plan', 'nodes'}},
        'retiredUsageNodes': accounting, 'turns': turns}, turn_ids, receipts)


def stored_execution(tree, *, _retired=None):
    """Keep owned placement/receipts and legacy history, not canonical bodies."""
    fields, turn_ids, receipts = _stored_execution_fields(tree, _retired=_retired)
    return {**fields, 'nodes': _stored_nodes(tree.get('nodes', []), turn_ids, receipts)}


def persist(home, state, cache, *, session_ids=None, by_id=None, references=None, scoped_result=False,
            undo=None, db=None, retain_native=None, message_preparation=None, pending_messages=None,
            execution_preparation=None, pending_execution=None):
    """SQLite keeps only the session list; presentation files change on demand."""
    from .automatic_history import INDEX_FIELDS
    result = dict(state)
    canvas = state.get('canvas', {})
    artifact = next((a for a in state.get('canvasArtifacts', []) if a['id'] == canvas.get('id')), None)
    if artifact and artifact.get('body'):
        result['canvas'] = {key: value for key, value in canvas.items() if key not in {'content', 'surface'}}
        from .canvas_versions import definition
        result['canvas']['$body'] = definition(artifact, canvas.get('selectedVersion'))['body']
    result['sessions'] = []
    retained = set(state.get('pinnedSessionIds', [])) | {state.get('selectedSessionId')}
    library = state.get('conversationOrganization', {})
    retained.update(library.get('archived', {}))
    retained.update(sid for row in library.get('collections', []) for sid in row['sessionIds'])
    if references is not None:
        if session_ids is None:
            references.clear()
    sessions = (state.get('sessions', []) if session_ids is None else
                (by_id[identity] for identity in session_ids if identity in by_id))
    for session in sessions:
        from .cold_display import MARKER
        if pending_execution is not None:
            pending_execution[session['id']] = None
        if pending_messages is not None:
            # Inline/native/cold-reference saves must retire older preparation
            # only when this save commits, including cold_display.retire's save
            # before it removes the resident field.
            pending_messages[session['id']] = None
        if session.get('historyManaged'):
            # Rebuild native catalog rows from their source. Persist only local
            # presentation overrides and startup selection/pin references.
            native_id = session.get('_catalogId') or uuid.uuid5(uuid.NAMESPACE_URL, f"amplifier-session:{session.get('nativeProject')}/{session.get('nativeIdentity') or session.get('runtimeSessionId') or session['id']}").hex
            revision = session.get('nativeRevision') or [0]
            baseline = session.get('_catalogRecentAt', revision[0] / 1e9)
            customized = (session['id'] in retained or session['id'] != native_id
                or retain_native is not None and retain_native(session)
                or session.get('titleSource') not in {None, 'native'}
                or bool(session.get('draftAttachments')) or bool(session.get('draft'))
                or bool(session.get('messageAnnotations')) or bool(session.get('messageQuotes'))
                or '_reportedPlan' in session
                or session.get('recentActivityAt', 0) > baseline
                or session.get('agentCreated') is True
                or bool(session.get('handoffProvenance'))
                or bool(dict.get(session, MARKER)))
            if customized:
                # Keep an explicit Stop revision in this saved reference only;
                # native index/default projections are not its authority.
                result['sessions'].append({**{key: session[key] for key in (*INDEX_FIELDS, 'interruptionRevision') if key in session}, '$native': True,
                    **({'_reportedPlan': copy.deepcopy(session['_reportedPlan'])}
                       if '_reportedPlan' in session else {}),
                    **({MARKER: copy.deepcopy(dict.get(session, MARKER)),
                        '_coldMessageCount': session.get('_coldMessageCount', 0),
                        '_coldNotifications': copy.deepcopy(session.get('_coldNotifications', []))}
                       if dict.get(session, MARKER) else {})})
            continue
        path = view_path(home, session)
        # Canonical content remains a lazy view, never another event/body cache.
        # Retain only the host's compact placement and exact lookup identities,
        # alongside pre-existing legacy records and owned accounting receipts.
        from .cold_display import saved as saved_cold, MARKER
        value = {key: item for key, item in saved_cold(session).items()
                 if key not in {'historyActivity', 'questions', 'workProjection', 'secretRequests', '_workObservationLineage'}}
        from .execution_working_set import PendingExecution
        owner = getattr(session, '_working_execution', None)
        if owner is not None and 'execution' not in value and db is not None and pending_execution is not None:
            reference = owner.stage()
            value[MARKER] = {**value.get(MARKER, {}), 'execution': reference}
            pending_execution[session['id']] = PendingExecution(owner, reference)
        if 'execution' in value:
            from . import execution_store
            raw_tree = value['execution']
            want_sqlite = db is not None and execution_store.use_sqlite_execution()
            if execution_preparation is not None and db is not None and pending_execution is not None:
                tree, reference = execution_preparation.stored(
                    db, session, raw_tree, pending_execution, use_sqlite=want_sqlite,
                )
            else:
                tree, reference = stored_execution(raw_tree), None
                if want_sqlite:
                    exposed = getattr(session, '_exposed_v3_ref', None)
                    existing_v3 = (
                        exposed
                        if execution_store.is_sqlite_reference(exposed)
                        and exposed.get('$sqliteExecution') == session['id']
                        else None
                    )
                    if (
                        existing_v3 is not None
                        or len(tree.get('retiredUsageNodes', ())) >= 128
                        or len(tree.get('nodes', ())) >= 128
                    ):
                        if not db.in_transaction:
                            db.execute('BEGIN')
                        db.execute('SAVEPOINT v3_persist')
                        try:
                            reference = execution_store.sync_tree(
                                db, (session['id'],), tree, existing_ref=existing_v3,
                            )
                            db.execute('RELEASE SAVEPOINT v3_persist')
                        except ValueError:
                            db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                            db.execute('RELEASE SAVEPOINT v3_persist')
                            if len(tree.get('retiredUsageNodes', ())) >= 128:
                                from .cold_display import execution_reference
                                reference = execution_reference(db, tree)
                        except BaseException:
                            db.execute('ROLLBACK TO SAVEPOINT v3_persist')
                            db.execute('RELEASE SAVEPOINT v3_persist')
                            raise
                    elif execution_store.has_any_rows(db):
                        execution_store.delete_session(db, session['id'])
                elif db is not None and len(tree.get('retiredUsageNodes', ())) >= 128:
                    from .cold_display import execution_reference
                    reference = execution_reference(db, tree)
            if reference is not None:
                value[MARKER] = {**value.get(MARKER, {}), 'execution': reference}
                value.pop('execution')
            else:
                value['execution'] = tree
        messages = value.get('messages')
        from . import message_store
        from .transcript_windows import INITIAL_MESSAGES
        if db is not None and message_store.should_externalize(messages):
            from .cold_display import notifications
            from .media_saved_aliases import binding_hint
            from .resource_files import put, put_prepared
            prior_messages_ref = (references.get(session['id'], {}) if references is not None else {}).get(MARKER, {}).get('messages')
            message_reference = None
            if message_store.use_sqlite_messages() or message_store.is_sqlite_reference(prior_messages_ref):
                if not db.in_transaction:
                    db.execute('BEGIN')
                db.execute('SAVEPOINT message_stage')
                try:
                    message_reference = message_store.sync_messages(
                        db, session['id'], messages, existing_ref=prior_messages_ref,
                    )
                    db.execute('RELEASE SAVEPOINT message_stage')
                except (ValueError, TypeError):
                    db.execute('ROLLBACK TO SAVEPOINT message_stage')
                    db.execute('RELEASE SAVEPOINT message_stage')
                    message_reference = None
            if message_reference is None:
                # Legacy resource-file fallback (disabled flag or embedded $resource).
                message_reference = (put_prepared(db, message_preparation.prepare(session, messages, pending_messages))
                                     if message_preparation is not None else put(db, messages))
            elif (message_preparation is not None
                    and any(isinstance(row, dict) and (row.get('via') == 'peer' or row.get('inputOrigin') == 'peer')
                            for row in messages)):
                # Keep committed-snapshot peer attribution intact for resident peer chats
                # without writing monolithic message files to artifacts/.
                message_preparation.prepare(session, messages, pending_messages)
            value[MARKER] = {**value.get(MARKER, {}),
                             'messages': binding_hint(session, message_reference, messages)}
            value['_coldMessageCount'] = len(messages)
            value['_coldNotifications'] = notifications(session)
            value.pop('messages')
        elif (db is not None and message_preparation is not None and isinstance(messages, list)
                and INITIAL_MESSAGES < len(messages) <= 100
                and any(isinstance(row, dict) and (row.get('via') == 'peer' or row.get('inputOrigin') == 'peer')
                        for row in messages)):
            # Keep the short history inline. Its existing commit callback can
            # still cache a detached snapshot for partial-page attribution.
            message_preparation.prepare(session, messages, pending_messages)
        workers = value.get('workers')
        if db is not None and isinstance(workers, list):
            from . import worker_store
            prior_workers_ref = (references.get(session['id'], {}) if references is not None else {}).get(MARKER, {}).get('workers')
            if (worker_store.use_sqlite_workers() or worker_store.is_sqlite_reference(prior_workers_ref)) and worker_store.should_externalize(workers):
                if not db.in_transaction:
                    db.execute('BEGIN')
                db.execute('SAVEPOINT worker_stage')
                try:
                    worker_ref = worker_store.sync_workers(
                        db, session['id'], workers, existing_ref=prior_workers_ref
                    )
                    db.execute('RELEASE SAVEPOINT worker_stage')
                    value[MARKER] = {**value.get(MARKER, {}), 'workers': worker_ref}
                    value.pop('workers')
                except (ValueError, TypeError):
                    db.execute('ROLLBACK TO SAVEPOINT worker_stage')
                    db.execute('RELEASE SAVEPOINT worker_stage')
        if isinstance(value.get('generations'), list):
            value['generations'] = [compact_generation_event(row) for row in value['generations'][-200:]]
        if isinstance(value.get('runtimeEvents'), list):
            persisted_events = compact_persisted_runtime_events(value['runtimeEvents'])
            if persisted_events:
                value['runtimeEvents'] = persisted_events
            else:
                value.pop('runtimeEvents', None)
        if isinstance(value.get('worktreeHandoffs'), list):
            value['worktreeHandoffs'] = [compact_worktree_handoff(row) for row in value['worktreeHandoffs']]
        if isinstance(value.get('worktreeInspection'), dict):
            value['worktreeInspection'] = compact_worktree_inspection(value['worktreeInspection'])
        if isinstance(value.get('task'), dict):
            value['task'] = compact_persisted_task(value['task'])
        # The compatible view and immutable resource represent the same value.
        # Encode once in the existing resource format, including exact Unicode.
        text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        prior = references.get(session['id'], {}) if references is not None else {}
        payload = prior.get('$viewPayload') if cache.get(str(path)) == text else None
        if payload is None and db is not None:
            from .resource_files import Prepared, put_prepared
            # SQLite's committed pointer owns the exact immutable projection.
            # view.json remains a compatible presentation, never the authority
            # for a newer transaction that failed before its pointer committed.
            encoded = text.encode()
            payload = put_prepared(db, Prepared(encoded, hashlib.sha256(encoded).hexdigest(), len(encoded)))
        if cache.get(str(path)) != text:
            if undo is not None:
                # Restore the pre-transaction presentation if SQLite rejects its
                # matching manifest. Reuse cached prior text only when the on-disk
                # file still matches the recorded stat witness; otherwise read disk.
                prior_text = _verified_prior_view_text(path, cache)
                undo.append((path, prior_text))
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # This replaceable compatibility view is not a history authority.
            # Its mutable readers may retain the old object during publication.
            from .presentation_files import atomic_write
            atomic_write(path, text)
            cache[str(path)] = text
            _record_view_witness(cache, path, text)
        # Passive owner checks need present scalar facts without loading the view
        # body. Do not invent defaults or backfill older sparse references.
        result['sessions'].append({**{key: session[key] for key in (
            'id', 'workspace', 'runtimeSessionId', 'sessionKind', 'workingDirectory',
            'executionRevision', 'interruptionRevision', 'externalAgent') if key in session}, '$view': 1,
                                   **({'$viewPayload': payload} if payload else {}),
                                   **({MARKER: copy.deepcopy(value[MARKER])} if value.get(MARKER) else {})})
    if references is not None:
        if session_ids is not None:
            retained_ids = {row['id'] for row in result['sessions']}
            for identity in session_ids - retained_ids:
                references.pop(identity, None)
        references.update((row['id'], row) for row in result['sessions'])
        if not scoped_result:
            result['sessions'] = list(references.values())
    return result
