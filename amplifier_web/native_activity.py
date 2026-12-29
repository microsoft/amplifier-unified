"""Bounded, ephemeral display policy over Foundation's native CI reader.

No payload bodies or inferred model reasoning are exposed. Exact associations
come from Foundation; incomplete and unassociated observations stay explicit.
"""
from datetime import datetime
from itertools import islice

from amplifier_foundation.session.history import associate_events

from .performance_diagnostics import measure, count

MAX_SCAN_EVENTS = 5000
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_ACTIVITY_EVENTS = 2000
_FIELDS = {'tool_call_id', 'call_id', 'message_id', 'tool_name', 'tool', 'name',
           'purpose', 'origin_module', 'prompt', 'provider', 'model', 'usage'}


def _time(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except (ValueError, TypeError):
        return None


def activity_page(reader, messages, visible, *, service=None):
    """Scan only on page opening; bound rows and discard raw API payloads."""
    events = []
    scanned = 0
    with measure(service, 'history.activity.scan', synchronous=True, session_id=reader.session_id):
        iterator = reader.iter_events(max_lines=MAX_SCAN_EVENTS, max_bytes=MAX_SCAN_BYTES)
        try:
            for event in islice(iterator, MAX_SCAN_EVENTS + 1):
                scanned += 1
                if scanned > MAX_SCAN_EVENTS:
                    break
                if event['event'] not in {'prompt:submit', 'tool:pre', 'tool:post', 'tool:error',
                                          'llm:request', 'llm:response', 'llm:error'}:
                    continue
                if len(events) >= MAX_ACTIVITY_EVENTS:
                    break
                data = event.get('data') or {}
                events.append({**{key: event.get(key) for key in ('event', 'session_id', 'timestamp', 'line')},
                               'data': {key: value for key, value in data.items() if key in _FIELDS}})
        finally:
            iterator.close()
    count(service, 'history.activity.events', scanned)
    diagnostics = [dict(code=d.code, source=d.source, line=d.line, severity=d.severity) for d in reader.diagnostics]
    if scanned > MAX_SCAN_EVENTS or len(events) >= MAX_ACTIVITY_EVENTS:
        diagnostics.append({'code': 'activity_scan_limit', 'source': 'events', 'severity': 'info', 'line': None})
    visible_by_index = {row['nativeIndex']: row for row in visible}
    nodes, turns = {}, {}
    unassociated = auxiliary = 0
    with measure(service, 'history.activity.associate', synchronous=True, session_id=reader.session_id):
        for association in associate_events(messages, events):
            event = events[association.event_index]
            if association.auxiliary:
                auxiliary += 1
                continue
            if association.turn_index is None:
                unassociated += 1
                continue
            anchor = visible_by_index.get(association.turn_message_index)
            if anchor is None or event['event'] == 'prompt:submit':
                continue
            data = event['data']
            # Only tool lifecycle IDs are complete enough to combine observations.
            # LLM rows without a stable call association remain observations instead
            # of inventing calls, duration, usage or a running state from old logs.
            call = data.get('tool_call_id') or data.get('call_id')
            if not event['event'].startswith('tool:') or not isinstance(call, str):
                unassociated += 1
                continue
            turn_id = 'native-turn:' + anchor['id']
            turns.setdefault(turn_id, {'id': turn_id, 'inputId': turn_id, 'anchorMessageId': anchor['id'],
                                      'phase': 'completed', 'nativeHistory': True, 'nativeIndex': anchor['nativeIndex'], 'label': 'Saved activity'})
            identity = 'native-tool:' + anchor['id'] + ':' + call
            node = nodes.setdefault(identity, {'id': identity, 'turnId': turn_id, 'kind': 'tool',
                'sessionId': reader.session_id, 'nativeHistory': True, 'toolCallId': call,
                'label': str(data.get('tool_name') or data.get('tool') or data.get('name') or 'Tool')[:160]})
            at = _time(event.get('timestamp'))
            if event['event'] == 'tool:pre':
                node.setdefault('phase', 'recorded')
                if at is not None:
                    node.setdefault('startedAt', at)
            else:
                node['phase'] = 'error' if event['event'] == 'tool:error' else 'completed'
                if at is not None:
                    node['endedAt'] = at
    return {'nodes': list(nodes.values()), 'turns': list(turns.values()), 'diagnostics': diagnostics,
            'unassociatedEvents': unassociated, 'auxiliaryEvents': auxiliary, 'scannedEvents': min(scanned, MAX_SCAN_EVENTS)}


def apply_activity(session, activity, *, append=False):
    from .execution_working_set import working
    owner = working(session)
    if owner is not None:
        # A changed native revision often contains only activity already shown
        # by the web owner. The exact merge policy then admits no nodes/turns;
        # only its final aggregation and diagnostics need to be applied.
        turns_only = owner._native_activity_v3_turns()
        if turns_only is not None:
            selected, allowed = _selection(session, turns_only, activity)
            if not allowed and (append or not any(row.get('nativeHistory') for row in turns_only['turns'])):
                if 'aggregateUsage' in owner.current:
                    has_nh = owner._native_activity_v3_has_native_history_nodes(check_nodes=not append)
                    if has_nh is False:
                        session['historyActivity'] = {
                            key: value for key, value in selected.items() if key not in {'nodes', 'turns'}
                        }
                        return
                else:
                    aggregate = owner._native_activity_v3_rollup()
                    if aggregate is not None:
                        owner.current['aggregateUsage'] = aggregate
                        session['historyActivity'] = {
                            key: value for key, value in selected.items() if key not in {'nodes', 'turns'}
                        }
                        return
        else:
            original = owner._native_activity_input()
            selected, allowed = _selection(session, original, activity)
            if not allowed and (append or not any(row.get('nativeHistory') for kind in ('nodes', 'turns') for row in original[kind])):
                recompute = 'aggregateUsage' not in original
                _finish_activity(session, original, selected, recompute_usage=recompute)
                if recompute:
                    owner.current['aggregateUsage'] = original['aggregateUsage']
                return
        # Real native display additions or topology repairs retain the existing
        # complete mutable contract, including current borrowed aliases/order.
    _apply_activity(session, activity, append=append)


def _apply_activity(session, activity, *, append=False):
    from .execution import ingest, rollup
    tree = session.setdefault('execution', {'nodes': [], 'turns': [], 'currentTurnId': None})
    changed = False
    if not append:
        for key in ('nodes', 'turns'):
            before = len(tree[key])
            tree[key] = [row for row in tree[key] if not row.get('nativeHistory')]
            changed |= len(tree[key]) != before
    activity, allowed = _selection(session, tree, activity)
    for turn in activity['turns']:
        if turn['id'] in allowed and not any(row['id'] == turn['id'] for row in tree['turns']):
            tree['turns'].append({**turn, 'aggregateUsage': rollup([])})
            changed = True
    for node in activity['nodes']:
        if node['turnId'] in allowed:
            ingest(session, node)
            next(row for row in tree['nodes'] if row['id'] == node['id'])['nativeHistory'] = True
            changed = True
    _finish_activity(session, tree, activity, recompute_usage=changed or 'aggregateUsage' not in tree)


def _selection(session, tree, activity):
    # Existing live/web work is richer. One policy handles both owner forms.
    actual_ids = {row.get('nativeIndex'): row['id'] for row in session.get('messages', []) if 'nativeIndex' in row}
    activity = {**activity, 'turns': [{**row, 'anchorMessageId': actual_ids.get(row.get('nativeIndex'), row['anchorMessageId'])} for row in activity['turns']]}
    web_anchors = {row.get('anchorMessageId') for row in tree['turns'] if not row.get('nativeHistory')}
    allowed = {row['id'] for row in activity['turns'] if row['anchorMessageId'] not in web_anchors}
    return activity, allowed


def _finish_activity(session, tree, activity, *, recompute_usage=True):
    if recompute_usage:
        from .execution import rollup
        tree['aggregateUsage'] = rollup([row for row in tree['nodes'] if row.get('kind') == 'llm'])
    session['historyActivity'] = {key: value for key, value in activity.items() if key not in {'nodes', 'turns'}}
