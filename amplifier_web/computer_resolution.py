"""Locality-safe computer resolution and per-client default associations (U-2).

Implements the ratified Computers v1 resolution rules (contracts/computers.v1.md):
- Explicit deviceId > explicit saved conversation selection > explicit
  owner-established per-client default association > sole ready host computer
  (only for a connected local originating client or locally-created schedule).
- Computers chosen only by default resolution are never saved as explicit
  conversation selections; legacy pre-U-2 host+target selections without an
  explicit marker are not treated as explicit picks.
- Remote, unknown, stale, disconnected, peer-originated, or conflicting origins
  never silently target a computer on the Amplifier host; they fail closed with
  caller-authorized ready computer candidates or Link computer guidance.
- Per-client default associations are pinned to owner, client, target binding
  key (stable across Reach caller binary upgrades, invalidated on target/alias
  replacement), and Reach's verified device_id. Unlink, revocation, or
  replacement records a durable invalidated tombstone so subsequent calls and
  restarts fail truthfully without host fallback and re-linking never restores
  the association until the owner explicitly sets or clears it.
"""
from __future__ import annotations

import copy
import hashlib
import json
import time

from .errors import AppError

REVOKED_STATUSES = frozenset({'revoked', 'unlinked', 'unauthorized', 'not_linked'})
REVOKED_ISSUE_CODES = frozenset({'revoked', 'unlinked', 'unauthorized', 'device_revoked', 'not_linked'})
REVOKED_TEXT_MARKERS = (
    'revoked',
    'unlinked',
    'not_linked',
    'not linked',
    'unauthorized',
    'device_revoked',
    'unknown device',
    'invalid token',
    'token expired',
)
HUMAN_INPUT_ORIGINS = frozenset({'ui', 'user', 'voice'})


def is_host_computer(computers, row) -> bool:
    """Uniform definition of a computer on the Amplifier host."""
    if not isinstance(row, dict):
        return False
    return (
        row.get('reachLocal') is True
        or row.get('managedBrowserOnly') is True
        or row.get('id') in getattr(computers, '_guest_bridges', ())
    )


def device_binding_key(row) -> str | None:
    """Stable target identity key across Reach caller binary upgrades.

    Changes whenever the linked target alias, host/remote flag, arguments,
    transport, or URL changes, while allowing Reach caller binary path upgrades.
    """
    if not isinstance(row, dict):
        return None
    payload = {
        'integration': row.get('integration'),
        'reachDevice': row.get('reachDevice'),
        'reachLocal': row.get('reachLocal') is True,
        'managedBrowserOnly': row.get('managedBrowserOnly') is True,
        'transport': row.get('transport'),
        'args': row.get('args'),
        'url': row.get('url'),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def verified_device_id(readiness) -> str | None:
    """Return the selected component's verified device_id when present."""
    if not isinstance(readiness, dict):
        return None
    device = readiness.get('device')
    if not isinstance(device, dict):
        return None
    value = device.get('device_id')
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def is_revoked_or_unlinked(readiness) -> bool:
    """True when the selected component reports a connection revoked or unlinked."""
    if not isinstance(readiness, dict):
        return False
    status = readiness.get('status')
    if isinstance(status, str) and status.strip().lower() in REVOKED_STATUSES:
        return True
    issues = readiness.get('issues')
    if not isinstance(issues, list):
        return False
    return any(
        isinstance(issue, dict)
        and isinstance(issue.get('code'), str)
        and issue['code'].strip().lower() in REVOKED_ISSUE_CODES
        for issue in issues
    )


def _text_mentions_revocation(text) -> bool:
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    return any(marker in lowered for marker in REVOKED_TEXT_MARKERS)


def is_revocation_error(exc: BaseException, *, structured_only: bool = False) -> bool:
    """Detect real Reach MCP revocation/unlinked/unauthorized error responses.

    When ``structured_only=True``, only structured component error codes match
    (preventing arbitrary page/tool error prose such as '401 Unauthorized' from
    false-positive tombstoning).
    """
    code = getattr(exc, 'code', None)
    if isinstance(code, str) and code.strip().lower() in REVOKED_ISSUE_CODES:
        return True
    receipt = getattr(exc, 'receipt', None)
    if isinstance(receipt, dict):
        structured = receipt.get('structuredContent')
        if isinstance(structured, dict):
            s_code = structured.get('code')
            if isinstance(s_code, str) and s_code.strip().lower() in REVOKED_ISSUE_CODES:
                return True
            if not structured_only and _text_mentions_revocation(structured.get('message')):
                return True
        if not structured_only:
            content = receipt.get('content')
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and _text_mentions_revocation(item.get('text')):
                        return True
    if not structured_only and _text_mentions_revocation(str(exc)):
        return True
    return False


def is_computer_ready(computers, row) -> bool:
    """Effective computer readiness (transport connected AND component not needs_setup/revoked)."""
    if not isinstance(row, dict) or row.get('connectionState') != 'ready':
        return False
    readiness = computers.readiness.get(row.get('id'))
    if not isinstance(readiness, dict):
        return True
    if is_revoked_or_unlinked(readiness):
        return False
    return readiness.get('ready') is True


def _persist_client_views(service, client_ids, *, strict: bool = False) -> None:
    """Persist client_views using deferred acknowledgement only after SQLite commit."""
    clients = getattr(service, 'clients', None)
    if clients is None or not client_ids:
        return
    valid_ids = [cid for cid in client_ids if cid in clients.records]
    if not valid_ids:
        return
    for cid in valid_ids:
        clients.dirty.add(cid)
    db = getattr(service, 'db', None)
    if db is None:
        return
    if getattr(db, 'in_transaction', False):
        # Stage inside the enclosing transaction without acknowledging early;
        # the owning transaction's commit persists and preserves dirty on rollback.
        for cid in valid_ids:
            clients.save(cid, defer_ack=True)
        return
    written = {}
    try:
        for cid in valid_ids:
            written.update(clients.save(cid, defer_ack=True))
        db.commit()
    except BaseException:
        try:
            db.rollback()
        except Exception:
            pass
        if strict:
            raise
        return
    clients.acknowledge(written)


def _invalidated_tombstone(device_id: str, owner) -> dict:
    return {
        'status': 'invalidated',
        'previousDeviceId': device_id,
        'owner': owner,
        'invalidatedAt': time.time(),
    }


def _matches_invalidation(assoc: dict, *, expected_verified_id: str | None, expected_binding_key: str | None) -> bool:
    if expected_verified_id is None and expected_binding_key is None:
        return True
    if expected_verified_id is not None and assoc.get('verifiedDeviceId') != expected_verified_id:
        return True
    return expected_binding_key is not None and assoc.get('bindingKey') != expected_binding_key


def invalidate_client_defaults(
    service,
    device_id: str,
    *,
    expected_verified_id: str | None = None,
    expected_binding_key: str | None = None,
) -> list[str]:
    """Permanently tombstone per-client defaults when unlinked, revoked, or replaced."""
    clients = getattr(service, 'clients', None)
    if clients is None or not isinstance(device_id, str) or not device_id:
        return []
    changed = []
    for cid, record in list(clients.records.items()):
        assoc = record.get('defaultComputer') if isinstance(record, dict) else None
        if not isinstance(assoc, dict) or assoc.get('status') == 'invalidated':
            continue
        if assoc.get('deviceId') != device_id:
            continue
        if _matches_invalidation(
            assoc,
            expected_verified_id=expected_verified_id,
            expected_binding_key=expected_binding_key,
        ):
            record['defaultComputer'] = _invalidated_tombstone(device_id, record.get('deviceOwner'))
            changed.append(cid)
    if changed:
        _persist_client_views(service, changed)
    return changed


def _association_valid(computers, record: dict, assoc, rows: list[dict]) -> str | None:
    if not isinstance(assoc, dict) or assoc.get('status') == 'invalidated':
        return None
    device_id = assoc.get('deviceId')
    saved_vid = assoc.get('verifiedDeviceId')
    saved_binding = assoc.get('bindingKey')
    if not all(isinstance(v, str) and v for v in (device_id, saved_vid, saved_binding)):
        return None
    if assoc.get('owner') != record.get('deviceOwner'):
        return None
    row = next((item for item in rows if item.get('id') == device_id), None)
    if row is None or device_binding_key(row) != saved_binding:
        return None
    readiness = computers.readiness.get(device_id)
    if is_revoked_or_unlinked(readiness):
        return None
    observed_vid = verified_device_id(readiness)
    if observed_vid is not None and observed_vid != saved_vid:
        return None
    return device_id


def resolve_client_default(computers, client_id: str, rows: list[dict]) -> tuple[str | None, bool]:
    """Validate and resolve a client's explicit owner-established default computer.

    Returns ``(device_id, invalidated)``. An existing tombstone or newly invalid
    association writes a durable tombstone so subsequent resolutions and restarts
    keep refusing truthfully without host fallback until the owner explicitly
    sets or clears the browser default.
    """
    clients = getattr(computers.service, 'clients', None)
    if clients is None or not isinstance(client_id, str):
        return None, False
    record = clients.records.get(client_id)
    if not isinstance(record, dict):
        return None, False
    assoc = record.get('defaultComputer')
    if assoc is None:
        return None, False
    if isinstance(assoc, dict) and assoc.get('status') == 'invalidated':
        return None, True
    valid_id = _association_valid(computers, record, assoc, rows)
    if valid_id is not None:
        return valid_id, False
    prev_id = assoc.get('deviceId') if isinstance(assoc, dict) and isinstance(assoc.get('deviceId'), str) else ''
    record['defaultComputer'] = _invalidated_tombstone(prev_id, record.get('deviceOwner'))
    _persist_client_views(computers.service, [client_id])
    return None, True


def set_client_default(computers, device_id: str | None, origin: str | None) -> dict:
    """Explicit owner-only action to set or clear this browser client's default computer."""
    if origin not in {'ui', 'user'}:
        raise AppError(
            'Only the owner in Settings → Computers can change a browser default computer.',
            403,
        )
    clients = getattr(computers.service, 'clients', None)
    client_id = clients.current.get() if clients is not None else None
    if clients is None or not isinstance(client_id, str) or client_id not in clients.records:
        raise AppError('Open Settings → Computers in a connected browser to set a browser default computer.', 409)
    record = clients.records[client_id]
    had_previous = 'defaultComputer' in record
    previous = copy.deepcopy(record.get('defaultComputer'))

    if device_id is None:
        record.pop('defaultComputer', None)
        next_id = None
    else:
        row = next((item for item in computers.rows() if item.get('id') == device_id), None)
        if row is None:
            raise AppError('The selected computer is no longer connected. Choose it again.', 409)
        readiness = computers.readiness.get(device_id)
        vid = verified_device_id(readiness)
        if not vid or is_revoked_or_unlinked(readiness):
            raise AppError(
                'Connect and verify this computer before setting it as this browser’s default.',
                409,
                code='computer_unverified',
            )
        binding_key = device_binding_key(row)
        if not binding_key:
            raise AppError('Could not verify this computer connection configuration.', 409)
        record['defaultComputer'] = {
            'status': 'active',
            'deviceId': device_id,
            'verifiedDeviceId': vid,
            'bindingKey': binding_key,
            'owner': record.get('deviceOwner'),
            'setAt': time.time(),
        }
        next_id = device_id

    try:
        _persist_client_views(computers.service, [client_id], strict=True)
    except Exception as exc:
        if had_previous:
            record['defaultComputer'] = previous
        else:
            record.pop('defaultComputer', None)
        raise AppError('Could not save the browser default computer.', 500) from exc
    return {'clientId': client_id, 'clientDefaultDeviceId': next_id}


def current_client_default(computers) -> str | None:
    """Pure read-only projection of the currently bound client's valid default computer."""
    clients = getattr(computers.service, 'clients', None)
    client_id = clients.current.get() if clients is not None else None
    if clients is None or not isinstance(client_id, str) or getattr(computers.service, 'smart_tools', None) is None:
        return None
    record = clients.records.get(client_id)
    if not isinstance(record, dict):
        return None
    return _association_valid(computers, record, record.get('defaultComputer'), computers.rows())


def _session_messages(service, sid: str | None) -> list[dict]:
    if not sid or not hasattr(service, '_session'):
        return []
    try:
        session = service._session(sid, hydrate=False)
    except Exception:
        return []
    messages = session.get('messages') if isinstance(session, dict) else None
    return messages if isinstance(messages, list) else []


def _schedule_origin_locality(service, message: dict) -> str:
    stamped = message.get('scheduleOriginLocality')
    if stamped in {'local', 'remote', 'unknown'}:
        return stamped
    run_id = message.get('scheduledRunId')
    schedules = getattr(service, 'schedules', None)
    store = getattr(schedules, 'store', None) if schedules is not None else None
    if not isinstance(run_id, str) or not run_id or store is None:
        return 'unknown'
    try:
        row = store.db.execute(
            'SELECT session_id, schedule_id FROM schedule_runs WHERE id=?',
            (run_id,),
        ).fetchone()
        if not row:
            return 'unknown'
        schedule = store.get(row[0], row[1])
        locality = schedule.get('originLocality') if isinstance(schedule, dict) else None
        return locality if locality in {'local', 'remote', 'unknown'} else 'unknown'
    except Exception:
        return 'unknown'


def _is_client_connected(service, sid: str | None, client_id: str) -> bool:
    if not hasattr(service, 'queues') or not hasattr(service, 'queue_clients'):
        return False
    from .agent_canvas import connected_clients
    return client_id in connected_clients(service, sid)


def _message_origin_override(service, sid: str | None, raw_bindings, raw_clients) -> dict | None:
    input_ids = [
        row.get('inputId')
        for row in (raw_bindings or [])
        if isinstance(row, dict) and isinstance(row.get('inputId'), str) and row.get('inputId')
    ]
    if not input_ids:
        return None
    by_input_id = {
        msg.get('inputId'): msg
        for msg in _session_messages(service, sid)
        if isinstance(msg, dict) and msg.get('inputId')
    }
    matched = [by_input_id[iid] for iid in input_ids if iid in by_input_id]
    if any(msg.get('inputOrigin') == 'peer' or msg.get('via') == 'peer' for msg in matched):
        return {'kind': 'peer', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    if any(
        msg.get('inputOrigin') is not None
        and msg.get('inputOrigin') not in (HUMAN_INPUT_ORIGINS | {'scheduler'})
        for msg in matched
    ):
        return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    if matched and len(matched) == len(input_ids) and all(msg.get('inputOrigin') == 'scheduler' for msg in matched):
        # Scheduled runs must have no browser client; a non-null client is conflicting.
        has_client = isinstance(raw_clients, list) and any(isinstance(c, str) and c for c in raw_clients)
        all_local = (not has_client) and all(_schedule_origin_locality(service, msg) == 'local' for msg in matched)
        return {
            'kind': 'conflicting' if has_client else 'schedule',
            'clientId': None,
            'locality': 'local' if all_local else 'unknown',
            'allowHostDefault': all_local,
        }
    return None


def _binding_origin_context(service, sid: str | None, binding: dict, clients) -> dict:
    raw_clients = binding.get('_inputClients')
    override = _message_origin_override(service, sid, binding.get('_inputBindings'), raw_clients)
    if override is not None:
        return override
    if not isinstance(raw_clients, list) or not raw_clients:
        return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    distinct = {c for c in raw_clients if isinstance(c, str) and c}
    has_missing = any(not isinstance(c, str) or not c for c in raw_clients)
    if len(distinct) > 1 or (distinct and has_missing):
        return {'kind': 'conflicting', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    if len(distinct) != 1:
        return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    cid = raw_clients[0]
    if clients is None or cid not in clients.records:
        return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    connected = _is_client_connected(service, sid, cid)
    locality = clients.transport_metadata(cid).get('locality')
    return {
        'kind': 'client',
        'clientId': cid,
        'locality': locality,
        'connected': connected,
        'allowHostDefault': connected and locality == 'local',
    }


def origin_context(service, sid: str | None, origin: str | None = None) -> dict:
    """Inspect the originating authenticated client or scheduled/peer provenance."""
    from .collaboration import BINDING

    binding = BINDING.get()
    clients = getattr(service, 'clients', None)
    if isinstance(binding, dict) and '_inputClients' in binding:
        return _binding_origin_context(service, sid, binding, clients)
    if clients is None:
        return {'kind': 'legacy', 'clientId': None, 'locality': 'local', 'allowHostDefault': True}
    bound = clients.current.get()
    if bound is None:
        if clients.records:
            return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
        return {'kind': 'legacy_local', 'clientId': None, 'locality': 'local', 'allowHostDefault': True}
    if bound not in clients.records:
        return {'kind': 'unknown', 'clientId': None, 'locality': None, 'allowHostDefault': False}
    locality = clients.transport_metadata(bound).get('locality')
    connected = True if origin in {'ui', 'user'} else _is_client_connected(service, sid, bound)
    return {
        'kind': 'client',
        'clientId': bound,
        'locality': locality,
        'connected': connected,
        'allowHostDefault': connected and locality == 'local',
    }


def _selection_refusal(computers, rows: list[dict], *, reason: str, invalidated_default: bool) -> AppError:
    ready = [
        {'id': row['id'], 'name': row.get('name') or row['id']}
        for row in rows
        if is_computer_ready(computers, row)
    ]
    labels = ', '.join(f"{item['name']} ({item['id']})" for item in ready)
    if invalidated_default:
        tail = (
            f'Choose a computer explicitly. Ready computers: {labels}.'
            if ready
            else 'Open Settings → Computers and use Link computer to connect one.'
        )
        message = f"This browser's default computer was unlinked, revoked, or replaced. {tail}"
    elif not rows:
        message = 'Choose or connect a computer first. Open Settings → Computers and use Link computer to connect one.'
    elif ready:
        message = f'Choose a computer first. Ready computers: {labels}.'
    else:
        message = 'Choose or connect a computer first. Open Settings → Computers to connect a computer or use Link computer.'
    return AppError(
        message,
        409,
        code='computer_not_selected',
        receipt={
            'reason': 'client_default_invalidated' if invalidated_default else reason,
            'readyComputers': ready,
            'linkComputerGuidance': not rows or not ready,
        },
    )


def explicit_saved_selection(computers, sid: str | None, rows: list[dict]) -> str | None:
    """Return the explicitly selected saved conversation deviceId, or None."""
    selection = computers.selections.get(sid, {}) if sid else {}
    if not isinstance(selection, dict) or selection.get('defaultResolved') is True:
        return None
    device_id = selection.get('deviceId') or None
    if not device_id:
        return None
    if selection.get('explicit') is True:
        return device_id
    # Legacy pre-U-2 builds silently persisted {'deviceId', 'target'} on default-resolved
    # calls to host computers. Treat unmarked host+target entries as non-explicit so
    # existing conversations do not keep pinning the host for remote clients.
    row = next((item for item in rows if item.get('id') == device_id), None)
    if row is not None and is_host_computer(computers, row) and selection.get('target'):
        return None
    return device_id


def resolve_computer(computers, sid: str | None, args: dict, *, origin: str | None = None) -> tuple[str, str]:
    """Resolve the target computer and its resolution source without silent host substitution."""
    rows = computers.rows()
    row_ids = {row['id'] for row in rows}

    explicit = args.get('deviceId')
    if explicit:
        if explicit not in row_ids:
            raise AppError('The selected computer is no longer connected. Choose it again.', 409)
        return explicit, 'explicit'

    saved = explicit_saved_selection(computers, sid, rows)
    if saved:
        if saved not in row_ids:
            raise AppError('The selected computer is no longer connected. Choose it again.', 409)
        return saved, 'conversation'

    ctx = origin_context(computers.service, sid, origin)
    invalidated_default = False
    if ctx['clientId']:
        associated, invalidated_default = resolve_client_default(computers, ctx['clientId'], rows)
        if associated:
            return associated, 'client_default'

    if ctx['allowHostDefault'] and not invalidated_default:
        host_ready = [
            row for row in rows
            if is_computer_ready(computers, row) and is_host_computer(computers, row)
        ]
        if len(host_ready) == 1:
            return host_ready[0]['id'], 'host_default'

    raise _selection_refusal(computers, rows, reason=ctx['kind'], invalidated_default=invalidated_default)
