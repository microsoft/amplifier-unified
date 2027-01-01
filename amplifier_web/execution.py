"""Deduplicated public execution tree and usage rollups (no reasoning payloads)."""
import copy
import math
import time

from .execution_working_set import (
    current as current_execution,
    exact as execution_record,
    refresh_usage as refresh_session_usage,
    turns_for_inputs,
)
from .token_usage import with_gross_tokens

LIVE_PHASES={'running','working','starting','queued','pending','retrying','idle','pausing','paused','resuming'}


def _empty_rollup():
    """Fast copy of canonical rollup([]) for leaf tool/worker nodes."""
    return {
        **{key: 0 for key in USAGE_KEYS},
        'metricKnownCalls': {key: 0 for key in USAGE_KEYS},
        'calls': 0, 'costUsd': 0.0, 'pricedCalls': 0, 'estimatedCalls': 0,
        'unknownCalls': 0, 'tokenUnknownCalls': 0, 'tokenPendingCalls': 0,
        'costPendingCalls': 0, 'costType': 'unavailable',
    }

def voice_usage_node(node):
    return node.get('lifecycle') == 'voice' or (node.get('kind') == 'llm'
        and node.get('provider') == 'OpenAI voice' and str(node.get('id', '')).startswith('voice:'))


def voice_usage_turns(tree):
    identities = {turn['id'] for turn in tree.get('turns', []) if turn.get('lifecycle') == 'voice'}
    # Older call-only turns predate explicit lifecycle ownership. Realtime
    # uses a response ID where Live uses "session"; manager input turns have
    # a different exact identity and must retain their work lifecycle.
    identities.update(node['turnId'] for node in tree.get('nodes', []) if voice_usage_node(node)
        and node.get('turnId') and str(node.get('id', '')).rsplit(':', 1)[0] == node['turnId'])
    return identities


def pending_voice_node(node):
    return voice_usage_node(node) and node.get('phase') in LIVE_PHASES and not node.get('endedAt')


def pending_voice_usage(tree):
    return any(pending_voice_node(node)
               for node in [*tree.get('nodes', []), *tree.get('retiredUsageNodes', [])]) or any(
        turn.get('lifecycle') == 'voice' and turn.get('phase') in LIVE_PHASES
        for turn in tree.get('turns', []))


def restore_voice_usage(session):
    """Only host restart/admission loses the provider observer, never manager idle."""
    reference = dict.get(session, '_coldFields', {}).get('execution', {})
    # A completed manager turn does not rule out a later Realtime response.
    # Legacy summaries need one exact-owner read; new metadata avoids it.
    if not dict.__contains__(session, 'execution') and reference.get('pendingVoice') is False:
        return False
    tree = current_execution(session)
    turns = voice_usage_turns(tree)
    changed = False
    ended = time.time()
    for node in [*tree.get('nodes', []), *tree.get('retiredUsageNodes', [])]:
        if not voice_usage_node(node) or node.get('phase') not in LIVE_PHASES or node.get('endedAt'):
            continue
        node.update(lifecycle='voice', phase='incomplete', endedAt=ended)
        if str(node.get('id', '')).endswith(':session'):
            node['usage'] = {**node.get('usage', {}), 'usageFinalized': False, 'usageStatus': 'incomplete'}
        changed = True
    for turn in tree.get('turns', []):
        if turn['id'] in turns and turn.get('phase') in LIVE_PHASES:
            turn.update(lifecycle='voice', phase='incomplete', endedAt=ended)
            changed = True
    if changed:
        refresh_session_usage(session)
    return changed


def interrupt_owned_workers(session, runtime_owner):
    """Retain unknown outcomes after the exact native process has exited.

    An independent chat, unbound historical row or replacement process is not
    owned by this receipt. Terminal results and reports remain authoritative.
    """
    if not runtime_owner:
        return
    for worker in session.get('workers', []):
        if (worker.get('runtimeOwnerId') == runtime_owner and
                (worker.get('status') in {'starting', 'running', 'working', 'queued', 'pending', 'stopping'}
                 or worker.get('persistent') and worker.get('status') == 'idle')):
            worker.update(status='interrupted', updatedAt=time.time())


def bind_runtime_turn(session, payload):
    """Reuse canonical native input ordering; transport arrival is not admission."""
    from .input_status import PREFIX, identity, timestamp
    owner = payload.get('runtimeOwnerId')
    exact = identity(payload.get('initial_input_id'))
    at = timestamp(payload.get('observedAt'))
    gen = identity(payload.get('generation_id'))
    if not owner or not exact or not gen or at is None:
        return
    entry = session.get('messageAnnotations', {}).get(PREFIX + exact, {})
    status = entry.get('inputStatus', {})
    if (entry.get('_closed') or status.get('generationId') != gen
            or entry.get('_generationStartedAt') != at
            or payload.get('interruptionRevision', 0) != session.get('interruptionRevision', 0)):
        return  # The canonical reducer rejected a stale, duplicate or pre-Stop start.
    for turn in turns_for_inputs(session, {exact}):
        if (turn.get('inputId', turn['id']) == exact
                and at >= turn.get('retriedAt', turn.get('startedAt', 0))):
            turn['runtimeOwnerId'] = owner
            turn['generationId'] = gen


def _pause_owned_workers(session, owner, identities=None):
    """Project the confirmed owner boundary, leaving unrelated outcomes intact."""
    if not owner:
        return
    for worker in session.get('workers', []):
        if not isinstance(worker, dict):
            continue
        status = worker.get('status')
        if (worker.get('runtimeOwnerId') == owner and isinstance(status, str) and status in LIVE_PHASES
                and (identities is None or
                     (worker.get('kind'), worker.get('id'), worker.get('callId')) in identities)):
            worker['status'] = 'paused'


def _native_status(session):
    from .conversation_participants import is_mixed_conversation, native_participant
    if is_mixed_conversation(session):
        native = native_participant(session)
        return native['status'] if native is not None else 'idle'
    return session.get('status', 'idle')


def _set_native_status(session, status):
    from .conversation_participants import is_mixed_conversation, set_native_participant_status
    if is_mixed_conversation(session):
        set_native_participant_status(session, status)
    else:
        session['status'] = status


def suspension_event(session, payload, *, current_owner=None):
    """Project the native suspension boundary without inventing turn completion."""
    stages = {'session.pause_requested': 'pausing', 'session.suspended': 'paused',
              'session.resuming': 'resuming', 'session.execution_resumed': 'working'}
    stage = stages.get(payload.get('event'))
    owner, epoch = payload.get('runtimeOwnerId'), payload.get('epoch')
    if (stage is None or not owner or not epoch
            or payload.get('interruptionRevision', 0) != session.get('interruptionRevision', 0)
            or _native_status(session) in {'stopped', 'stopping'}):
        return False
    prior = session.get('executionSuspension') or {}
    if (stage == 'resuming' and prior.get('state') == 'working'
            and prior.get('epoch') == epoch and prior.get('runtimeOwnerId') == owner
            and prior.get('interruptionRevision') == payload.get('interruptionRevision', 0)
            and prior.get('generationId') == payload.get('generation_id')):
        # Between turns the native claim is confirmed before jobs are restored.
        # Its later progress event cannot undo that same confirmed continuation.
        return False
    if 'generation_id' in payload and payload['generation_id'] is None:
        # This instance is holding delegated work/queued input between turns.
        # The parent remains completed: no synthetic turn or execution node.
        if stage == 'pausing':
            if owner != current_owner:
                return False
        else:
            if (prior.get('epoch') != epoch or owner not in {prior.get('runtimeOwnerId'), current_owner}):
                return False
            if prior.get('generationId') is not None:
                # Pause can be requested at the parent's final checkpoint.
                # Only its actual completion permits the live boundary to
                # replace that projection; never reopen its finished turn.
                tree = current_execution(session)
                if not any(turn.get('generationId') == prior['generationId']
                           and turn.get('runtimeOwnerId') == prior.get('runtimeOwnerId')
                           and turn.get('endedAt') and turn.get('phase') == 'completed'
                           for turn in tree.get('turns', [])):
                    return False
        _set_native_status(session, stage)
        session['executionSuspension'] = {'state': stage, 'epoch': epoch,
            'runtimeOwnerId': owner, 'interruptionRevision': session.get('interruptionRevision', 0)}
        if stage == 'paused':
            _pause_owned_workers(session, owner)
        return True
    tree = current_execution(session)
    turn = next((row for row in tree.get('turns', []) if row['id'] == tree.get('currentTurnId')), None)
    if (not turn or turn.get('endedAt') or not turn.get('generationId')
            or payload.get('generation_id') and turn['generationId'] != payload['generation_id']):
        return False
    if stage == 'pausing':
        if owner != turn.get('runtimeOwnerId') or turn.get('phase') not in LIVE_PHASES:
            return False
    elif (prior.get('epoch') != epoch or prior.get('generationId') != turn['generationId']
          or owner not in {turn.get('runtimeOwnerId'), current_owner}):
        return False
    _set_native_status(session, stage)
    if turn:
        turn['phase'] = 'paused' if stage != 'working' else 'running'
        if stage == 'working' and payload.get('runtimeOwnerId'):
            turn['runtimeOwnerId'] = payload['runtimeOwnerId']
    if stage == 'paused':
        _pause_owned_workers(session, owner)
    session['executionSuspension'] = {'state': stage, 'epoch': epoch,
        'generationId': turn['generationId'], 'runtimeOwnerId': owner,
        'interruptionRevision': session.get('interruptionRevision', 0)}
    return True


def restore_suspension(session, home):
    """Preserve a proved native pause on reload; never schedule its execution."""
    marker = session.get('executionSuspension') or {}
    if marker.get('state') not in {'pausing', 'paused', 'resuming'}:
        return False
    from .conversation_participants import native_execution_id
    from .execution_suspension import read, generation_id
    identity = native_execution_id(session) or session['id']
    try:
        record = read(home, identity)
    except (ValueError, OSError):
        return False  # Keep the corrupt private record; it authorizes no resume.
    if (not record or record['state'] != 'paused' or record.get('kind') == 'child'
            or record['epoch'] != marker.get('epoch')
            or record['interruptionRevision'] != session.get('interruptionRevision', 0)
            or generation_id(record) != marker.get('generationId')
            or _native_status(session) in {'stopped', 'stopping'}):
        return False
    if generation_id(record) is not None:
        tree = current_execution(session)
        turn = next((row for row in tree.get('turns', []) if row['id'] == tree.get('currentTurnId')), None)
        if not turn or turn.get('generationId') != marker['generationId'] or turn.get('endedAt'):
            return False
        turn['phase'] = 'paused'
    _set_native_status(session, 'paused')
    session['executionSuspension'] = {**marker, 'state': 'paused'}
    # Older hosts saved job.paused as running, especially after the parent turn
    # finished. Recover the projection from this exact saved continuation only.
    identities = {('job', row.get('job_id'), row.get('call_id'))
                  for row in record['envelope'].get('jobs', [])
                  if isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key]
                                                 for key in ('job_id', 'call_id'))}
    identities.update(('session', row['sessionId'], row['delegation']['tool_call_id'])
                      for row in record.get('children', []))
    _pause_owned_workers(session, marker.get('runtimeOwnerId'), identities)
    return True


def interrupt_runtime_execution(session, runtime_owner):
    """Confirmed process loss settles its records, not the next prepared input.

    Missing attribution is unknown, never evidence that a replacement's work
    belonged to this process. Whole-host restore retains interrupt_unfinished.
    """
    if not runtime_owner:
        return False
    tree = current_execution(session)
    if tree.get('currentTurnId'):
        execution_record(session, 'turns', {'id': tree['currentTurnId']})
    independent = voice_usage_turns(tree)
    owned = [turn for turn in tree.get('turns', [])
             if turn.get('runtimeOwnerId') == runtime_owner and turn['id'] not in independent]
    live = [turn for turn in owned if turn.get('phase') in LIVE_PHASES]
    current = next((turn for turn in owned if turn['id'] == tree.get('currentTurnId')), None)
    current_lost = current is not None and current in live
    # Reuse the canonical input uncertainty reducer on exact owned annotations.
    # A newer retry's generation cannot inherit the prior process's loss.
    from .input_status import interrupt, PREFIX
    annotations = session.get('messageAnnotations', {})
    selected = {PREFIX + turn.get('inputId', turn['id']): annotations[PREFIX + turn.get('inputId', turn['id'])]
                for turn in owned if PREFIX + turn.get('inputId', turn['id']) in annotations
                and annotations[PREFIX + turn.get('inputId', turn['id'])].get('inputStatus', {}).get('generationId')
                    in (None, turn.get('generationId'))}
    interrupt({'messageAnnotations': selected})
    ended = time.time()
    for turn in live:
        turn.update(phase='interrupted', endedAt=ended)
    changed = False
    for node in tree.get('nodes', []):
        if (node.get('runtimeOwnerId') == runtime_owner and node.get('phase') in LIVE_PHASES
                and not node.get('endedAt') and not voice_usage_node(node)):
            node.update(phase='interrupted', endedAt=ended)
            changed = True
    if changed:
        refresh_session_usage(session)
    if current_lost:
        session['status'] = 'interrupted'
        if not session.get('error'):
            summary = 'Work was interrupted before its outcome could be confirmed.'
            session.update(error=summary, errorAt=ended, failure={
                'category': 'execution_interrupted', 'summary': summary,
                'guidance': 'Some actions may have finished. Review saved results before continuing; no work was replayed.',
                'errorType': 'ExecutionInterrupted', 'recordedAt': ended})
    # Process cleanup is required even if runtime.error/session.closed already
    # settled the display, or its parent finished with unfinished native jobs.
    return current is not None


def interrupt_unfinished(session):
    """Settle lost execution without interpreting a later warm worker as success."""
    from .input_status import interrupt
    status_changed = interrupt(session)
    reference = dict.get(session, '_coldFields', {}).get('execution', {})
    if (not dict.__contains__(session, 'execution')
            and (reference.get('pendingWork') is False or
                 'pendingWork' not in reference and reference.get('pendingObservation') is False
                 and session.get('status') not in {'working', 'starting', 'ready', 'stopping'})
            and session.get('status') != 'working'):
        return status_changed
    tree = current_execution(session)
    independent = voice_usage_turns(tree)
    live = any(turn.get('phase') in LIVE_PHASES and turn['id'] not in independent
               for turn in tree.get('turns', []))
    if not live and session.get('status') != 'working':
        return status_changed
    finish(session, 'interrupted')
    session['status'] = 'interrupted'
    if not session.get('error'):
        summary = 'Work was interrupted before its outcome could be confirmed.'
        session['error'] = summary
        session['errorAt'] = time.time()
        session['failure'] = {
            'category': 'execution_interrupted', 'summary': summary,
            'guidance': 'Some actions may have finished. Review saved results before continuing; no work was replayed.',
            'errorType': 'ExecutionInterrupted',
            'recordedAt': session['errorAt'],
        }
    return True


def interrupt_unfinished_workers(session):
    """Settle saved live/idle/paused worker rows when a non-suspended host restarts."""
    reference = dict.get(session, '_coldFields', {}).get('execution', {})
    if (not dict.__contains__(session, 'execution')
            and getattr(session, '_working_execution', None) is None
            and reference.get('executionProjection') in {1, 2, 3}
            and reference.get('pendingObservation') is False):
        return False
    tree = current_execution(session)
    ended = time.time()
    changed = False
    for row in tree.get('nodes', []) + tree.get('retiredUsageNodes', []):
        if row.get('kind') == 'worker' and row.get('phase') in LIVE_PHASES:
            row['phase'] = 'interrupted'
            if not row.get('endedAt'):
                row['endedAt'] = ended
            changed = True
    return changed

USAGE_KEYS=('inputTokens','outputTokens','cacheReadTokens','cacheWriteTokens','totalTokens','grossInputTokens','grossTotalTokens','reasoningTokens')

def ensure_turn(session,identity,label='', *, started_at=None):
    from .execution_working_set import working
    owner = working(session)
    tree = owner.current if owner is not None else session.setdefault('execution', {'nodes': [], 'turns': [], 'currentTurnId': None})
    if identity and owner is not None:
        execution_record(session, 'turns', {'id': identity})
    if identity and not any(t['id']==identity for t in tree['turns']):
        from .duration_hints import shape, estimate
        request_shape = shape(session, identity, label)
        from .execution_working_set import recent_turns
        hint = estimate(recent_turns(session), request_shape) if request_shape is not None else None
        from .input_status import timestamp
        started = timestamp(started_at)
        if started is None:
            started = time.time()
        tree['turns'].append({'id':identity,'inputId':identity,'label':label[:100],'startedAt':started,'phase':'running','aggregateUsage':rollup([]),
                             **({'durationShape': request_shape} if request_shape else {})})
        session['turnDurationHint'] = {**hint, 'inputId': identity, 'startedAt': started} if hint else None
    anchor_turns(session)
    if identity:tree['currentTurnId']=identity
    return tree


def anchor_turns(session):
    """Pin work where it began, including voice work without a visible input ID.

    A null anchor means before the first message. Never move a saved anchor when
    a later transcript, response, completion, or worker update arrives.
    """
    unanchored = [turn for turn in current_execution(session).get('turns', []) if 'anchorMessageId' not in turn]
    if not unanchored:
        return
    messages=[m for m in session.get('messages',[]) if m.get('id')]
    for turn in unanchored:
        exact=next((m for m in messages if m.get('role')=='user' and (
            m['id'] in {turn.get('messageId'),turn.get('userMessageId')} or
            any(m.get(key) and m[key] in {turn.get('inputId'),turn.get('id')}
                for key in ('inputId','voiceInputId')))),None)
        started=turn.get('startedAt')
        preceding=[m for m in messages if isinstance(started,(int,float)) and
                   isinstance(m.get('createdAt'),(int,float)) and m['createdAt']<=started]
        anchor=exact or (preceding[-1] if preceding else None)
        turn['anchorMessageId']=anchor['id'] if anchor else None


def rollup(calls):
    return _append_rollup(None, calls)


def _append_rollup(prefix, calls):
    """Continue the same per-call fold, never add separately rounded totals."""
    if prefix is None:
        result={key:0 for key in USAGE_KEYS}
        result['metricKnownCalls']={key:0 for key in USAGE_KEYS}
        result.update(calls=0,costUsd=0.0,pricedCalls=0,estimatedCalls=0,unknownCalls=0,tokenUnknownCalls=0,tokenPendingCalls=0,costPendingCalls=0)
    else:
        result=copy.deepcopy(prefix)
    result['calls']+=len(calls)
    voice_calls=[node for node in calls if any(key in (node.get('usage') or {}) for key in ('voiceSeconds','usageFinalized'))]
    if voice_calls:
        if 'voiceSessionCalls' not in result:
            result.update(voiceSessionCalls=0,voiceKnownCalls=0,voicePendingCalls=0,voiceIncompleteCalls=0)
        result['voiceSessionCalls']+=len(voice_calls)
    for node in calls:
        usage=with_gross_tokens(node.get('usage') or {})
        for key in USAGE_KEYS:
            value=usage.get(key)
            if isinstance(value,(int,float)) and value>=0:
                result[key]+=value
                result['metricKnownCalls'][key]+=1
        pending=node.get('phase',node.get('status')) in LIVE_PHASES and not node.get('endedAt')
        if type(usage.get('voiceSeconds')) in (int,float) and math.isfinite(usage['voiceSeconds']) and usage['voiceSeconds'] >= 0:
            result['voiceSeconds']=result.get('voiceSeconds',0)+usage['voiceSeconds']
            result['voiceKnownCalls']+=1
        if 'voiceSeconds' in usage or 'usageFinalized' in usage:
            result['voicePendingCalls']+=int(pending)
            result['voiceIncompleteCalls']+=int(not pending and usage.get('usageFinalized') is not True)
        if not usage or not any(k in usage for k in ('inputTokens','outputTokens','totalTokens')):
            result['tokenUnknownCalls']+=1
            result['tokenPendingCalls']+=int(pending)
        cost=usage.get('costUsd')
        if isinstance(cost,(int,float)) and cost>=0:
            result['costUsd']+=cost;result['pricedCalls']+=1
            result['estimatedCalls']+=int(usage.get('costType')=='estimated')
        else:
            result['unknownCalls']+=1
            result['costPendingCalls']+=int(pending)
    result['costType']='unavailable' if not result['pricedCalls'] else 'partial' if result['unknownCalls'] else 'estimated' if result['estimatedCalls'] else 'reported'
    reasons=sorted(set(result.get('costUnavailableReasons', [])) | {node['usage']['costUnavailableReason'] for node in calls
        if isinstance((node.get('usage') or {}).get('costUnavailableReason'),str)})
    if reasons:result['costUnavailableReasons']=reasons
    return result


def _detach_event_value(value):
    """Detach containers from an incoming event payload so stack aliases never block exclusively_owned()."""
    kind = type(value)
    if kind is dict:
        return {k: _detach_event_value(v) for k, v in value.items()}
    if kind is list:
        return [_detach_event_value(v) for v in value]
    if kind is tuple:
        return tuple([_detach_event_value(v) for v in value]) if value else ()
    if kind is set:
        return {_detach_event_value(v) for v in value}
    if kind is frozenset:
        return frozenset([_detach_event_value(v) for v in value]) if value else frozenset()
    if isinstance(value, (dict, list, tuple, set, frozenset)):
        return copy.deepcopy(value)
    return value


def ingest(session,event):
    """Ingest an execution event into the session tree; return True if accepted, False if ignored/stale."""
    tree=ensure_turn(session,None)
    identity=event.get('id')
    if not identity:return False
    allowed={'id','revision','producerId','budgetRevision','admittedAt','parentId','turnId','admissionInputId','generationId','runtimeOwnerId','purpose','sessionId','rootSessionId','kind','phase','label','toolCallId','provider','model','routing','runId','parentProvider','startedAt','endedAt','usage','summary','input','output','error','lifecycle','failure','liveObservation'}
    safe={k:v for k,v in event.items() if k in allowed}
    if safe.get('kind') == 'llm' and 'modelOutcome' in event:
        from .model_outcome import public_outcome
        safe.update(public_outcome(event['modelOutcome']))
    from .tool_observations import metadata as tool_metadata
    safe.update(tool_metadata(event))
    for key in ('assignmentId', 'assignmentRevision', 'assignmentReservation'):
        if key in event:
            safe[key] = event[key]
    if event.get('kind') == 'tool' and event.get('label') in {'image_generate', 'nano-banana'} and event.get('imageGeneration'):
        from .image_generation import metadata
        image = metadata(event['imageGeneration'])
        if image:
            safe['imageGeneration'] = image
    if 'routing' in safe:
        from .host.model_selection import public_routing
        safe['routing'] = public_routing(safe['routing'])
    if safe.get('kind') != 'tool':
        for key in ('input','output','error'):safe.pop(key,None)
    # Detach nested containers from the caller's event payload so a live
    # stack-frame reference (e.g. on_runtime_event's payload) never fails
    # exclusively_owned() during post-save WorkingExecution promotion.
    for key, value in list(safe.items()):
        if isinstance(value, (dict, list, tuple, set, frozenset)):
            safe[key] = _detach_event_value(value)
    node=execution_record(session, 'nodes', {'id': identity})
    prior_topology = tuple(node.get(key) for key in ('kind', 'parentId', 'turnId')) if node else None
    if node:
        new_worker_run = False
        if (
            safe.get('kind') == 'worker'
            and node.get('kind') == 'worker'
            and safe.get('runId')
            and safe['runId'] != node.get('runId')
        ):
            safe_start = safe.get('startedAt')
            node_start = node.get('startedAt')
            both_timed = isinstance(safe_start, (int, float)) and isinstance(node_start, (int, float))
            # Reject demonstrably older runs against both live and settled workers.
            if both_timed and safe_start < node_start:
                return False
            # A settled worker (other than interrupted, which is resumable after restart)
            # requires a strictly newer startedAt to admit a different runId.
            if (
                node.get('phase') not in LIVE_PHASES
                and node.get('phase') != 'interrupted'
                and not (both_timed and safe_start > node_start)
            ):
                return False
            new_worker_run = True
        if not new_worker_run and safe.get('revision', 0) < node.get('revision', 0): return False
        if node.get('phase') == 'outcome_unknown' and safe.get('phase') in LIVE_PHASES and safe.get('revision', 0) <= node.get('revision', 0): return False
        if node.get('kind') == 'llm' and node.get('endedAt') and not safe.get('endedAt') and safe.get('revision', 0) <= node.get('revision', 0): return False
        if new_worker_run:
            for field in ('provider', 'model', 'parentProvider', 'routing'):
                node.pop(field, None)
        if (safe.get('kind') == 'tool' and safe.get('toolObservationId')
                and safe['toolObservationId'] != node.get('toolObservationId')):
            # A new exact observation cannot inherit another event's details.
            for field in ('input', 'output', 'error', 'inputDetail', 'outputDetail',
                          'errorDetail', '_eventFields', 'inputSummary', 'outcomeSummary', 'inputPreview', 'actionPath', 'tool'):
                node.pop(field, None)
        if event.get('liveObservation') and event.get('phase') == 'running':
            for field in ('input', 'output', 'error', 'inputDetail', 'outputDetail', 'errorDetail', '_eventFields', 'imageGeneration'):
                node.pop(field, None)
        node.update(safe)
    else:
        node=safe;tree['nodes'].append(node)
    # Existing owner/channel admission and node revision ordering have already
    # accepted this observation. Plan is a display value, never a Done gate.
    if (event.get('kind') == 'tool' and event.get('label') == 'todo'
            and event.get('phase') == 'completed'
            and event.get('sessionId') == event.get('rootSessionId') == session['id']
            and 'reportedPlan' in event):
        from .chat_plan import accepted_report
        reported = accepted_report({'todos': event['reportedPlan']})
        if reported is not None:
            session['_reportedPlan'] = {'items': reported}
    from .input_status import execution as observe_input_execution
    observe_input_execution(session, event)
    from .client_presentation import observe_execution as observe_presentation
    observe_presentation(session, node, tree)
    # Tool output/progress cannot change model-call usage. Preserve the existing
    # aggregates when neither call membership nor ownership/turn mapping changed.
    # A late parent or an unassigned turn still requires the complete rebuild.
    if node.get('kind') in {'tool', 'worker'} and tree.get('aggregateUsage') is not None:
        from .execution_working_set import working
        owner = working(session)
        topology = tuple(node.get(key) for key in ('kind', 'parentId', 'turnId'))
        if (prior_topology == topology and node.get('aggregateUsage') is not None
                and (owner is None or owner.reference.get('unassignedNodes') is False)
                and all(row.get('turnId') for row in tree['nodes'])):
            return True
        if (owner is None and prior_topology is None and node.get('turnId')
                and all(row.get('turnId') and row.get('parentId') != identity
                        for row in tree['nodes'])):
            node['aggregateUsage'] = _empty_rollup()
            return True
    refresh_session_usage(session)
    return True


def refresh_usage(tree):
    _reduce_usage(tree)


def _reduce_usage(tree):
    """Canonical full reduction; private groups may seed an ordered continuation."""
    lookup={n['id']:n for n in tree['nodes']}
    for candidate in tree['nodes']:
        if not candidate.get('turnId'):
            parent=lookup.get(candidate.get('parentId'),{})
            candidate['turnId']=parent.get('turnId') or tree.get('currentTurnId')
    # Usage is counted once per LLM call. Tool/worker summaries never add their
    # own accumulated totals, preventing double counting at every ancestor.
    calls=[n for n in tree['nodes'] if n.get('kind')=='llm']
    descendants={n['id']:[] for n in tree['nodes']}
    by_turn={}
    for call in calls:
        by_turn.setdefault(call.get('turnId'),[]).append(call)
        cursor=call;seen=set()
        while cursor and cursor['id'] not in seen:
            seen.add(cursor['id']);descendants[cursor['id']].append(call)
            cursor=lookup.get(cursor.get('parentId'))
    for candidate in tree['nodes']:
        d_calls = descendants[candidate['id']]
        candidate['aggregateUsage'] = rollup(d_calls) if d_calls else _empty_rollup()
    # A live event must not rescan every historical call for every old turn.
    for turn in tree['turns']:
        t_calls = by_turn.get(turn['id'])
        turn['aggregateUsage'] = rollup(t_calls) if t_calls else _empty_rollup()
    tree['aggregateUsage']=rollup(calls) if calls else _empty_rollup()
    return calls, descendants, by_turn, lookup


def generation_turns(session):
    """Project exact root outcomes over older idle/completed receipts."""
    outcomes, generations = {}, {}
    events = session.get('generations', [])
    starts = [event for event in events if event.get('event') == 'generation.started'
              and event.get('sessionId') == session.get('id') and event.get('rootSessionId') == session.get('id')]
    started_generations = {event.get('generation_id') for event in starts if event.get('generation_id')}
    started_inputs = {event.get('initial_input_id') for event in starts if isinstance(event.get('initial_input_id'), str)}
    for order, event in enumerate(events):
        kind = event.get('event')
        if kind not in {'generation.started', 'generation.finished', 'generation.failed', 'generation.detached'}:
            continue
        # Older failure receipts omitted the owner fields. Detached recovery
        # requires explicit root ownership; a child cannot settle its parent.
        default = session.get('id') if kind == 'generation.failed' else None
        if (event.get('sessionId', default) != session.get('id')
                or event.get('rootSessionId', default) != session.get('id')):
            continue
        generation = event.get('generation_id') or ('legacy', order)
        rank = generations.setdefault(generation, len(generations))
        identities = [event.get('initial_input_id')] if kind == 'generation.started' else event.get('input_ids', [])
        for identity in identities:
            if not isinstance(identity, str):continue
            if kind != 'generation.started' and identity in started_inputs and generation not in started_generations:
                # Retention may have dropped an older generation's start. A
                # late terminal receipt with unknown order cannot supersede
                # this input's observed admission merely by arriving later.
                continue
            previous = outcomes.get(identity)
            if previous and (previous[0] > rank or previous[0] == rank and (
                    previous[1].get('event') == 'generation.failed' or kind == 'generation.started')):
                continue
            outcomes[identity] = (rank, event)
    from .execution_working_set import readonly
    turns = []
    for turn in readonly(session).get('turns', []):
        receipt = outcomes.get(turn.get('inputId', turn.get('id')))
        event = receipt[1] if receipt else {}
        if event.get('event') == 'generation.failed':
            turn = {**turn, 'phase': 'error'}
        elif (event.get('event') == 'generation.detached'
                and (turn.get('status') or turn.get('phase')) in {'completed', 'complete', 'done', 'success', 'recorded'}):
            # Repair only a settled success/unknown display. Live turns still
            # await the host's Stop outcome. An explicit retry can reuse its
            # input ID: only the latest root generation owns that outcome.
            turn = {**turn, 'phase': 'interrupted'}
            turn.pop('status', None)
            ended = event.get('at')
            if isinstance(ended, (int, float)):turn['endedAt'] = ended
        turns.append(turn)
    return turns


def fail_generation(session, input_ids):
    """A manager failure supersedes an earlier idle receipt for its own inputs."""
    identities = {value for value in input_ids if isinstance(value, str)}
    for turn in turns_for_inputs(session, identities):
        turn['phase'] = 'error'
        turn.setdefault('endedAt', time.time())


def finish(session,status='completed'):
    from .input_status import interrupt
    # Legacy call-only evidence has no terminal generation correlation. Idle
    # cannot turn it into Done or leave an unconfirmed timer running forever.
    interrupt(session, unbound_only=status == 'completed')
    tree=current_execution(session)
    ended=time.time()
    independent = voice_usage_turns(tree)
    for turn in tree.get('turns',[]):
        if turn.get('phase') in LIVE_PHASES and turn['id'] not in independent:turn.update(phase=status,endedAt=ended)
    for node in tree.get('nodes',[]):
        # Foreground turn settlement cannot end separately scheduled naming
        # or delegated work. Background calls settle from their own provider
        # lifecycle, or after the host confirms their worker process exited.
        if node.get('kind') != 'worker' and node.get('sessionId') == node.get('rootSessionId') and node.get('phase') in LIVE_PHASES and not node.get('endedAt') and node.get('lifecycle')!='background' and not voice_usage_node(node):
            node.update(phase='interrupted' if status=='completed' else status,endedAt=ended)
    if 'nodes' in tree:refresh_session_usage(session)


def finish_background(session,identities,status='interrupted'):
    """Settle only calls observed in the process whose exit was confirmed."""
    tree=current_execution(session);targets=set(identities);changed=False;ended=time.time()
    for node in tree.get('nodes',[]):
        if node['id'] in targets and node.get('lifecycle')=='background' and node.get('phase') in LIVE_PHASES and not node.get('endedAt'):
            node.update(phase=status,endedAt=ended);changed=True
    if changed:refresh_session_usage(session)
