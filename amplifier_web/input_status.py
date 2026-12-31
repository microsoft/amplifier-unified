"""Small exact-input display receipts in the existing annotation store.

This is not admission, request membership, a model-read receipt or a goal ledger.
Only native root lifecycle and live execution observations can advance it.

The public ``receipt`` is derived when a row is annotated, from the stored phase,
the currently actionable human decisions and the currently running workers.
It is never stored as a fact.
"""
import copy
import math
import time

PREFIX = 'input-status:'
PHASES = {'queued', 'included', 'working', 'waiting', 'done', 'failed', 'unknown'}
BASES = {'generation_started', 'execution_observed', 'generation_finished',
         'waiting_workers', 'generation_failed', 'generation_detached',
         'steering_queued', 'steering_context', 'steering_failed',
         'steering_unknown', 'human_decision', 'execution_interrupted',
         'no_evidence'}
RECEIPT_VERSION = 1
RUNNING_WORKERS = {'queued', 'pending', 'starting', 'running', 'working', 'stopping'}
# Receipts that live facts can change without a new lifecycle observation.
WATCHED_RECEIPTS = {'needs_input', 'background'}
TERMINAL_RANK = {'generation_finished': 1, 'waiting_workers': 1,
                 'generation_detached': 2, 'generation_failed': 3}


def identity(value):
    return value if isinstance(value, str) and 0 < len(value) <= 200 else None


def timestamp(value):
    try:
        return value if type(value) in (int, float) and math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


def native_input_id(role, marker):
    if (role == 'user' and isinstance(marker, dict) and type(marker.get('version')) is int
            and marker.get('version') == 1 and marker.get('kind') in ('user', 'steer')):
        return identity(marker.get('id'))
    return None


def input_id(row):
    if row.get('role') != 'user' or row.get('nativeInputAmbiguous'):
        return None
    web, native = identity(row.get('inputId')), identity(row.get('nativeInputId'))
    if web and native and web != native:
        return None
    return web or native


def public(value, expected):
    if (not isinstance(value, dict) or type(value.get('version')) is not int or value.get('version') != 1
            or value.get('inputId') != expected
            or not isinstance(value.get('phase'), str) or value['phase'] not in PHASES
            or not isinstance(value.get('basis'), str) or value['basis'] not in BASES):
        return None
    result = {key: value[key] for key in ('version', 'inputId', 'phase', 'basis')}
    for key in ('startedAt', 'updatedAt', 'endedAt'):
        if timestamp(value.get(key)) is not None:
            result[key] = value[key]
    if identity(value.get('generationId')):
        result['generationId'] = value['generationId']
    if value['phase'] == 'failed' and isinstance(value.get('failure'), dict):
        result['failure'] = copy.deepcopy(value['failure'])
    ack = value.get('quietAck')
    if (isinstance(ack, dict) and isinstance(ack.get('emoji'), str)
            and identity(ack.get('messageId'))):
        result['quietAck'] = {'emoji': ack['emoji'], 'messageId': ack['messageId']}
    return result


def _unobserved(exact):
    return {'version': 1, 'inputId': exact, 'phase': 'unknown', 'basis': 'no_evidence'}


def pending_decisions(session):
    """Yield only the decisions that a person can act on now."""
    automatic = set(session.get('_autoSettling') or ())
    for approval in session.get('approvals') or ():
        if (not isinstance(approval, dict) or approval.get('status') not in (None, 'pending')
                or approval.get('resolutionReason')):
            continue
        # Full access settles these itself. An explicit human requirement or a
        # failed automatic delivery still needs the person.
        if (approval.get('id') in automatic and not approval.get('requiresHuman')
                and not approval.get('deliveryError')):
            continue
        yield 'approval', approval, identity(approval.get('inputId'))
    for question in session.get('questions') or ():
        if isinstance(question, dict) and question.get('status') == 'pending':
            yield 'question', question, identity(question.get('sourceInputId'))


def _needs_input(session, exact):
    bound = [(kind, record) for kind, record, owner in pending_decisions(session)
             if owner == exact and identity(record.get('id'))]
    if not bound:
        return None
    kind, record = bound[0]
    value = {'kind': kind, 'id': record['id'], 'count': len(bound)}
    if identity(record.get('messageId')):
        value['messageId'] = record['messageId']
    return value


def workers_running(session):
    """Runs inside ``_save``, so a cold worker body is never loaded for it.

    Resident rows answer directly; a cold reference carries its active count.
    """
    if not dict.__contains__(session, 'workers'):
        reference = dict.get(session, '_coldFields', {}).get('workers') or {}
        return reference.get('activeCount', 0) > 0
    return any(isinstance(row, dict) and row.get('status') in RUNNING_WORKERS
               for row in dict.__getitem__(session, 'workers') or ())


def receipt(session, entry, status, needs_input=None):
    """What happened to this input, in priority order. None means show nothing."""
    if needs_input:
        return 'needs_input'
    phase, basis = status.get('phase'), status.get('basis')
    if phase == 'failed':
        return 'problem'
    # Entries written before receipts existed are never relabelled.
    if entry.get('receiptVersion', 0) < RECEIPT_VERSION:
        return None
    if basis == 'execution_interrupted':
        return 'interrupted'
    if phase in {'queued', 'included', 'working'}:
        return 'working'
    if phase not in {'done', 'waiting'}:
        return None
    if entry.get('_empty'):
        return 'empty'
    if phase == 'waiting' and not entry.get('_backgroundEnded') and workers_running(session):
        return 'background'
    return 'quiet' if status.get('quietAck') else 'done'


def annotate(session, row):
    """O(1) lookup per requested row; a display ID/text never binds an input."""
    result = {key: value for key, value in row.items() if key != 'inputStatus'}
    exact = input_id(row)
    if exact:
        entry = _entry(session, exact)
        status = public(entry.get('inputStatus'), exact) or _unobserved(exact)
        needs = _needs_input(session, exact)
        derived = receipt(session, entry, status, needs)
        if derived:
            status['receipt'] = derived
        if needs:
            status['needsInput'] = needs
        # A client keeps the newest copy, so a receipt change must be newer
        # even when no lifecycle observation moved the stored time.
        changed = timestamp(entry.get('_receiptAt'))
        if changed is not None and changed > status.get('updatedAt', 0):
            status['updatedAt'] = changed
        result['inputStatus'] = status
    return result


def _entry(session, exact):
    entry = session.get('messageAnnotations', {}).get(PREFIX + exact, {})
    return entry if isinstance(entry, dict) and public(entry.get('inputStatus'), exact) else {}


def _save(session, exact, status, *, generation_start=None, closed=False):
    # Fixed-size scalar annotation per input; no content, calls, jobs or event tail.
    entry = {'inputStatus': status, '_closed': closed}
    if status.get('basis') in TERMINAL_RANK:
        entry['_terminalRank'] = TERMINAL_RANK[status['basis']]
    if timestamp(generation_start) is not None:
        entry['_generationStartedAt'] = generation_start
    prior = _entry(session, exact)
    carried = {key: prior[key] for key in ('_receipt', '_receiptAt', '_needsInput') if key in prior}
    unversioned = {key: value for key, value in prior.items() if key != 'receiptVersion'}
    if {**entry, **carried} == unversioned:
        return  # A repeated observation cannot upgrade a historical entry.
    session.setdefault('messageAnnotations', {})[PREFIX + exact] = {
        **entry, **carried, 'receiptVersion': RECEIPT_VERSION}
    if status.get('basis') == 'waiting_workers':
        _watch(session, {*(session.get('_receiptWatch') or ()), exact})


def _watch(session, inputs):
    if inputs:
        session['_receiptWatch'] = sorted(inputs)
    else:
        session.pop('_receiptWatch', None)


def refresh(session):
    """Advance an annotation's public time when live facts change what it shows.

    Visits only inputs with a pending decision or background work, never the
    whole annotation store. Stored lifecycle times keep ordering evidence.
    Returns whether any receipt or ``needsInput`` changed.
    """
    watched = set(session.get('_receiptWatch') or ())
    candidates = watched | {owner for _, _, owner in pending_decisions(session) if owner}
    if not candidates:
        return False
    keep, changed = set(), False
    for exact in candidates:
        entry = _entry(session, exact)
        needs = _needs_input(session, exact)
        if not entry:
            key = PREFIX + exact
            if not needs or key in session.get('messageAnnotations', {}):
                continue
            # A decision can bind an input that no lifecycle observation reached.
            # Without receiptVersion it never claims more than needs_input.
            entry = {'inputStatus': _unobserved(exact)}
            session.setdefault('messageAnnotations', {})[key] = entry
        status = entry['inputStatus']
        derived = receipt(session, entry, status, needs)
        # One decision can replace another, or the count can move, while the
        # receipt itself stays ``needs_input``.
        if derived != entry.get('_receipt') or needs != entry.get('_needsInput'):
            shown = max(timestamp(entry.get('_receiptAt')) or 0, timestamp(status.get('updatedAt')) or 0)
            entry['_receipt'] = derived
            entry['_needsInput'] = needs
            entry['_receiptAt'] = max(time.time(), shown + .001)
            changed = True
        if derived != 'needs_input' and status.get('basis') == 'waiting_workers' and derived != 'background':
            entry['_backgroundEnded'] = True  # Later, unrelated work is not this turn's.
        # A watched turn stays watched until it ends, so an open historical
        # window also hears how it finished after its decision was resolved.
        if derived in WATCHED_RECEIPTS or derived == 'working' and exact in watched:
            keep.add(exact)
    if keep != watched:
        _watch(session, keep)
    return changed


def quiet_ack(session, exact, generation_id):
    status = _entry(session, exact).get('inputStatus', {}) if identity(exact) else {}
    return status.get('quietAck') if status.get('generationId') == generation_id else None


def ending(session, input_ids, generation_id, *, quiet_ack=None, empty=False):
    """Record how this exact finished generation closed, on its covered inputs."""
    for exact in input_ids:
        entry = _entry(session, exact) if identity(exact) else {}
        status = entry.get('inputStatus', {})
        if status.get('generationId') != generation_id or status.get('phase') not in {'done', 'waiting'}:
            continue
        if quiet_ack:
            entry['inputStatus'] = {**status, 'quietAck': dict(quiet_ack)}
        if empty:
            entry['_empty'] = True


def _root(session, event):
    return (identity(session.get('id')) is not None and event.get('sessionId') == session.get('id')
            and event.get('rootSessionId') == session.get('id'))


def record_failure(session, failure):
    """Keep the existing diagnosis beside only its exact failed input receipt."""
    gen = failure.get('generationId')
    for exact in failure.get('inputIds') or [failure.get('inputId')]:
        if not identity(exact):
            continue
        entry = _entry(session, exact)
        status = entry.get('inputStatus', {})
        if status.get('phase') != 'failed' or not gen or status.get('generationId') != gen:
            continue
        saved = copy.deepcopy(failure)
        support = ((status.get('failure') or {}).get('runtimeReport') or session.get('runtimeReport') or {}).get('support')
        if support:
            saved['runtimeReport'] = {'support': copy.deepcopy(support)}
        entry['inputStatus'] = {**status, 'failure': saved}


def current_generation_epoch(session, gen):
    """After Stop, only its existing exact generation/epoch binding can run."""
    revision = session.get('interruptionRevision', 0)
    if revision == 0:
        return True
    active = session.get('collaborationGeneration') or {}
    return (active.get('id') == gen and type(active.get('interruptionRevision')) is int
            and active['interruptionRevision'] == revision)


def generation(session, event):
    """Source observation time orders explicit retries, not late arrival time."""
    if not _root(session, event):
        return
    kind, gen = event.get('event'), identity(event.get('generation_id'))
    at = timestamp(event.get('observedAt'))
    if not gen or at is None:
        return  # Legacy/missing ownership or observation evidence is unknown.
    if kind == 'generation.started':
        revision = event.get('interruptionRevision', 0)
        if type(revision) is not int or revision != session.get('interruptionRevision', 0):
            return  # Source admission epoch, not arrival after Stop.
        exact = identity(event.get('initial_input_id'))
        if not exact:
            return
        entry = _entry(session, exact)
        prior = entry.get('inputStatus', {})
        if prior.get('generationId') == gen:
            return  # Duplicate starts cannot reopen a terminal/lost generation.
        previous_start = entry.get('_generationStartedAt', prior.get('updatedAt'))
        if timestamp(previous_start) is not None and at <= previous_start:
            return
        if entry.get('_closed') and timestamp(prior.get('updatedAt')) is not None and at <= prior['updatedAt']:
            return  # A start observed before Stop/loss cannot restart its timer.
        _save(session, exact, {'version': 1, 'inputId': exact, 'generationId': gen,
            'phase': 'working', 'basis': 'generation_started', 'startedAt': at,
            'updatedAt': at}, generation_start=at)
        return
    phases = {'generation.finished': ('waiting', 'waiting_workers') if event.get('active_job_ids')
              else ('done', 'generation_finished'),
              'generation.failed': ('failed', 'generation_failed'),
              'generation.detached': ('unknown', 'generation_detached')}
    if (kind not in phases or not isinstance(event.get('input_ids'), list)
            or not current_generation_epoch(session, gen)):
        return
    phase, basis = phases[kind]
    for exact in dict.fromkeys(value for value in event['input_ids'] if identity(value)):
        entry = _entry(session, exact)
        prior = entry.get('inputStatus', {})
        if entry.get('_closed') and prior.get('basis') == 'execution_interrupted':
            continue  # Loss fences all terminals until an explicit newer start.
        if prior.get('generationId') not in (None, gen):
            continue  # An unseen generation terminal cannot order itself after a retry.
        # Failed/detached evidence may correct a success receipt, never vice versa.
        if (entry.get('_terminalRank', TERMINAL_RANK.get(prior.get('basis'), 0)) >= TERMINAL_RANK[basis]
                or timestamp(entry.get('_generationStartedAt')) is not None
                and at < entry['_generationStartedAt']):
            continue
        status = {'version': 1, 'inputId': exact, 'generationId': gen,
                  'phase': phase, 'basis': basis, 'updatedAt': at, 'endedAt': at}
        if timestamp(prior.get('startedAt')) is not None:
            status['startedAt'] = prior['startedAt']
        _save(session, exact, status,
              generation_start=entry.get('_generationStartedAt'), closed=True)


def execution(session, event):
    if (not _root(session, event) or event.get('liveObservation') is not True
            or event.get('canonicalHistory') or event.get('nativeHistory')
            or event.get('lifecycle') in {'background', 'voice'}
            or event.get('kind') not in {'llm', 'tool'}
            or event.get('purpose')
            or event.get('phase') not in {'running', 'working', 'retrying'}):
        return
    exact = identity(event.get('admissionInputId'))
    started = timestamp(event.get('startedAt'))
    if not exact or started is None:
        return
    entry = _entry(session, exact)
    prior = entry.get('inputStatus', {})
    gen = identity(event.get('generationId'))
    if (not current_generation_epoch(session, gen)
            or entry.get('_closed') or prior.get('generationId') not in (None, gen)
            or timestamp(prior.get('updatedAt')) is not None and started < prior['updatedAt']):
        return
    # The admission cause proves observed execution only. It says nothing about
    # fitted request membership, provider entry or a model reading this input.
    status = {'version': 1, 'inputId': exact, 'phase': 'working',
              'basis': 'execution_observed', 'updatedAt': started,
              'startedAt': prior.get('startedAt', started)}
    if gen:
        status['generationId'] = gen
    _save(session, exact, status, generation_start=entry.get('_generationStartedAt'))


def steering(session, message):
    """Use the existing exact message/target-generation delivery reducer."""
    exact = input_id(message)
    evidence = message.get('steering', {})
    gen = identity(evidence.get('generationId'))
    disposition = evidence.get('disposition')
    mapping = {'queued': ('queued', 'steering_queued'),
               'applied': ('included', 'steering_context'),
               'held': ('failed', 'steering_failed'),
               'unknown': ('unknown', 'steering_unknown')}
    if not exact or not gen or disposition not in mapping or not current_generation_epoch(session, gen):
        return
    entry = _entry(session, exact)
    prior = entry.get('inputStatus', {})
    corrected_delivery = prior.get('basis') == 'steering_failed' and disposition == 'applied'
    if (entry.get('_closed') and not corrected_delivery or prior.get('generationId') not in (None, gen)
            or prior.get('basis') in {'steering_context', 'execution_observed', 'generation_started'}):
        return
    phase, basis = mapping[disposition]
    at = timestamp(evidence.get('contextAt' if disposition == 'applied' else 'queuedAt'))
    if at is None:
        at = time.time()
    status = {'version': 1, 'inputId': exact, 'generationId': gen,
              'phase': phase, 'basis': basis, 'updatedAt': at}
    _save(session, exact, status, generation_start=entry.get('_generationStartedAt'),
          closed=disposition == 'held')


def interrupt(session, *, unbound_only=False):
    """Explicit loss/Stop/restart only; idle and tool failure never imply success."""
    at, changed = time.time(), False
    for key, entry in session.get('messageAnnotations', {}).items():
        if not key.startswith(PREFIX) or not isinstance(entry, dict):
            continue
        status = public(entry.get('inputStatus'), key[len(PREFIX):])
        if not status:
            continue
        if unbound_only and status.get('generationId'):
            continue
        if status.get('phase') not in {'queued', 'included', 'working', 'waiting'}:
            continue
        entry['inputStatus'] = {**status, 'phase': 'unknown',
                               'basis': 'execution_interrupted', 'updatedAt': at,
                               'endedAt': status.get('endedAt', at)}
        entry['_closed'] = True
        changed = True
    return changed