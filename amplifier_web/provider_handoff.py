"""Consent-scoped one-time static API key handoff owner (U-5).

Implements LH5, LH6, and LH7 of ``contracts/local-app-setup-handoff.v1.md``:
- Agents request handoff by registered target ID only (never filesystem paths,
  never secret names, never ambient env opt-in).
- Owner selects an eligible static API key and approves via Amplifier's existing
  user-only ``approval.respond`` owner with mandatory ``expectedRequestHash`` and
  hard Full-access / headless fences (``requiresHuman: True``).
- Approval binds cryptographically (SHA-256 digest) to the exact credential,
  source kind, target, secret name, delivery mode, and replacement flag.
- Two-phase durable delivery (``pending_approval`` -> ``delivering`` committed
  before target I/O -> non-blocking ``asyncio.to_thread`` delivery -> terminal
  ``granted`` / ``failed`` / ``unknown``) ensures truthful crash/post-commit
  recovery and interrupted temp-file cleanup without stalling the event loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from typing import Any

from .errors import AppError
from .provider_handoff_targets import (
    HandoffUncertainError,
    cleanup_interrupted_temp_file,
    deliver_secret,
    discover_connections,
    inspect_target,
    is_windows_platform,
    make_temp_filename,
    parse_target_id,
    resolve_secret_for_option,
)

HANDOFF_RECORD_KIND = 'provider_handoff'
APPROVAL_PREFIX = 'provider-handoff:'
HANDOFF_TTL_SECONDS = 15 * 60
TERMINAL_STATES = frozenset({'granted', 'declined', 'failed', 'unavailable', 'unknown'})

TRUST_BOUNDARY_DISCLOSURE = (
    'This one-time handoff writes only the selected static API key and grants the target '
    'no access to Amplifier\'s other keys, chats, or settings via this interface. '
    'Filesystem permissions alone do not isolate mutually untrusted processes sharing '
    'the same OS user account.'
)
REVOCATION_DISCLOSURE = (
    'The target receives an independent one-time copy with zero runtime coupling to Amplifier. '
    'To revoke access authoritatively, rotate or revoke the API key at the provider '
    '(deleting the target file does not invalidate a key already copied).'
)


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


def _string(maximum: int) -> dict[str, Any]:
    return {'type': 'string', 'maxLength': maximum}


def definitions(schema_fn: Any, string_fn: Any) -> dict[str, tuple[str, dict[str, Any]]]:
    """Return action definitions for AppService registration."""
    return {
        'providerHandoff.request': (
            'Request owner consent for a one-time static API key handoff to a host-registered local app (Vigil or Agent Instance). '
            'Only registered target IDs (<kind>:<slug>) are accepted — never filesystem paths or secret names. '
            'Only the authenticated owner can opt into ambient environment credentials or approve delivery.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'target': string_fn(120),
                    'providerFamily': string_fn(64),
                    'requestId': string_fn(64),
                    'includeAmbientEnv': {'type': 'boolean'},
                },
                ['target'],
            ),
        ),
        'providerHandoff.status': (
            'Read the non-sensitive receipt status of a provider handoff request.',
            schema_fn(
                {
                    'sessionId': string_fn(200),
                    'requestId': string_fn(64),
                },
                ['requestId'],
            ),
        ),
    }


PROVIDER_HANDOFF_ACTIONS: dict[str, tuple[str, dict[str, Any]]] = definitions(_schema, _string)


def _intent_hash(session_id: str, target: str, provider_family: str | None, include_ambient: bool) -> str:
    payload = json.dumps(
        {
            'sessionId': session_id,
            'target': target,
            'providerFamily': (provider_family or '').strip().lower() or None,
            'includeAmbientEnv': bool(include_ambient),
        },
        sort_keys=True,
        separators=(',', ':'),
    )
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def _receipt(record: dict[str, Any], *, effective_state: str | None = None) -> dict[str, Any]:
    """Return ONLY non-sensitive LH7 receipt fields (never secret material)."""
    state = effective_state or record['state']
    out: dict[str, Any] = {
        'requestId': record['requestId'],
        'state': state,
        'providerLabel': record.get('providerLabel'),
        'target': record['target'],
        'deliveryMode': record.get('deliveryMode'),
    }
    if record.get('reason') and state != 'granted':
        out['reason'] = record['reason']
    return out


def _public_option(opt: dict[str, Any]) -> dict[str, Any]:
    """Strip internal digest when exposing option choices on the consent card."""
    source_kind = opt.get('sourceKind')
    provenance = (
        f'Ambient process environment ({opt.get("envVar")}) — explicitly opted in by owner'
        if source_kind == 'ambient_env'
        else (f'Amplifier private key store ({opt.get("envVar")})' if source_kind == 'keys_env' else 'Amplifier user settings')
    )
    return {
        'optionId': opt['optionId'],
        'providerLabel': opt['providerLabel'],
        'providerFamily': opt['providerFamily'],
        'module': opt['module'],
        'sourceKind': source_kind,
        'envVar': opt.get('envVar'),
        'preview': opt['preview'],
        'provenance': provenance,
    }


def _approval_card(record: dict[str, Any]) -> dict[str, Any]:
    target = record['target']
    display = record.get('targetDisplayName') or target
    replaces = bool(record.get('replacesExisting'))
    delivery_mode = record.get('deliveryMode') or 'private-file'
    secret_name = record.get('secretName') or ''
    replace_note = (
        f' This WILL replace the existing {secret_name} credential in {display}.'
        if replaces
        else f' No existing {secret_name} credential will be overwritten.'
    )
    ambient_note = (
        ' Includes ambient process environment credentials explicitly opted in by owner.'
        if record.get('includeAmbientEnv')
        else ''
    )
    return {
        'id': f'{APPROVAL_PREFIX}{record["requestId"]}',
        'kind': 'provider-handoff',
        'requiresHuman': True,
        'tool': 'providerHandoff',
        'title': f'Share an AI API key with {display}',
        'prompt': (
            f'Select one eligible static API key to copy once to {display} '
            f'({target}, secret {secret_name}, via {delivery_mode}).{replace_note}{ambient_note}'
        ),
        'options': ['allow', 'deny'],
        'status': 'pending',
        'createdAt': record['createdAt'],
        'expiresAt': record['expiresAt'],
        'handoff': {
            'requestId': record['requestId'],
            'target': target,
            'targetDisplayName': display,
            'secretName': secret_name,
            'deliveryMode': delivery_mode,
            'replacesExisting': replaces,
            'includeAmbientEnv': bool(record.get('includeAmbientEnv')),
            'options': [_public_option(o) for o in record.get('options', [])],
            'ineligible': record.get('ineligible', []),
            'trustBoundaryDisclosure': TRUST_BOUNDARY_DISCLOSURE,
            'revocationDisclosure': REVOCATION_DISCLOSURE,
            'onceOnly': True,
            'fullAccessExempt': True,
        },
    }


class ProviderHandoffs:
    """Durable, once-only owner-consented static API key handoff coordinator."""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._records: dict[str, dict[str, Any]] = {}
        self._in_flight: set[str] = set()
        self._expiry_timers: dict[str, asyncio.TimerHandle] = {}
        self._load_and_reconcile_on_startup()

    def close(self) -> None:
        for handle in list(self._expiry_timers.values()):
            handle.cancel()
        self._expiry_timers.clear()

    def request_hash(self, approval_id: str) -> str:
        """Compute canonical SHA-256 request hash binding the consent card & exact option digests."""
        rid = approval_id[len(APPROVAL_PREFIX):] if approval_id.startswith(APPROVAL_PREFIX) else approval_id
        record = self._records.get(rid)
        if record is None:
            raise AppError('Provider handoff approval not found.', 404)
        return self._compute_request_hash(record)

    @staticmethod
    def _compute_request_hash(record: dict[str, Any]) -> str:
        canonical = json.dumps(
            {
                'requestId': record['requestId'],
                'sessionId': record['sessionId'],
                'target': record['target'],
                'secretName': record.get('secretName'),
                'deliveryMode': record.get('deliveryMode'),
                'replacesExisting': bool(record.get('replacesExisting')),
                'includeAmbientEnv': bool(record.get('includeAmbientEnv')),
                'options': record.get('options', []),
                'expiresAt': record.get('expiresAt'),
            },
            sort_keys=True,
            separators=(',', ':'),
        )
        return hashlib.sha256(canonical.encode('utf-8')).hexdigest()

    def _now(self) -> float:
        return time.time()

    def _store_record(self, record: dict[str, Any]) -> None:
        """Persist one handoff record into shell_records (never writes raw secrets)."""
        encoded = json.dumps(record, ensure_ascii=False, separators=(',', ':'))
        with self.service.db:
            self.service.db.execute(
                'INSERT OR REPLACE INTO shell_records(kind, id, value) VALUES(?, ?, ?)',
                (HANDOFF_RECORD_KIND, record['requestId'], encoded),
            )
        self._records[record['requestId']] = record

    def _load_and_reconcile_on_startup(self) -> None:
        """Reconcile in-progress and unanswered handoffs truthfully across host restart (LH7).

        - ``pending_approval`` (never approved before restart) -> ``failed`` (``host_restarted``).
        - ``delivering`` (delivery started before crash / post-commit persistence failed) ->
          clean up any interrupted ``.handoff-*.tmp`` file and record truthful ``unknown``.
        """
        rows = self.service.db.execute(
            'SELECT id, value FROM shell_records WHERE kind = ?',
            (HANDOFF_RECORD_KIND,),
        ).fetchall()
        now = self._now()
        dirty_sessions: set[str] = set()
        for row in rows:
            try:
                record = json.loads(row[1])
            except (TypeError, ValueError):
                continue
            if not isinstance(record, dict) or not record.get('requestId'):
                continue
            rid = str(record['requestId'])
            state = record.get('state')
            if state == 'pending_approval':
                record['state'] = 'failed'
                record['reason'] = 'host_restarted'
                record['updatedAt'] = now
                self._store_record(record)
                self._update_session_card(record, status='expired', reason='host_restarted', dirty=dirty_sessions)
            elif state == 'delivering':
                temp_name = record.get('tempFileName')
                if temp_name and record.get('deliveryMode') == 'private-file':
                    cleanup_interrupted_temp_file(record['target'], temp_name)
                record['state'] = 'unknown'
                record['reason'] = 'interrupted_during_delivery'
                record['tempFileName'] = None
                record['updatedAt'] = now
                self._store_record(record)
                self._update_session_card(record, status='unknown', reason='interrupted_during_delivery', dirty=dirty_sessions)
            else:
                self._records[rid] = record
        # AppService.__init__ runs _save_full immediately after startup reconcilers,
        # persisting any updated approval cards cleanly without a premature scoped publish.

    def _update_session_card(
        self,
        record: dict[str, Any],
        *,
        status: str,
        reason: str | None = None,
        dirty: set[str] | None = None,
    ) -> None:
        sid = record.get('sessionId')
        if not sid:
            return
        session = next(
            (s for s in self.service.state.get('sessions', []) if s.get('id') == sid),
            None,
        )
        if not session:
            return
        aid = f'{APPROVAL_PREFIX}{record["requestId"]}'
        for approval in session.get('approvals', []):
            if approval.get('id') == aid:
                approval['status'] = status
                if reason:
                    approval['resolutionReason'] = reason
                if dirty is not None:
                    dirty.add(sid)
                break

    def _cancel_timer(self, request_id: str) -> None:
        handle = self._expiry_timers.pop(request_id, None)
        if handle is not None:
            handle.cancel()

    def _schedule_expiry(self, record: dict[str, Any]) -> None:
        rid = record['requestId']
        self._cancel_timer(rid)
        delay = max(0.05, float(record.get('expiresAt', 0)) - self._now())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._expiry_timers[rid] = loop.call_later(
            delay,
            lambda: asyncio.create_task(self._expire_timer_fired(rid)),
        )

    async def _expire_timer_fired(self, request_id: str) -> None:
        self._expiry_timers.pop(request_id, None)
        async with self.service.lock:
            record = self._records.get(request_id)
            if record and record.get('state') == 'pending_approval':
                if self._expire_if_needed(record):
                    self.service._publish_changes(sessions={record['sessionId']})

    def _expire_if_needed(self, record: dict[str, Any]) -> bool:
        """Expire a genuinely unanswered pending_approval record after TTL (never expires delivering/unknown)."""
        if record.get('state') != 'pending_approval':
            return False
        if self._now() < float(record.get('expiresAt', 0)):
            return False
        self._cancel_timer(record['requestId'])
        record['state'] = 'failed'
        record['reason'] = 'expired'
        record['updatedAt'] = self._now()
        self._store_record(record)
        self._update_session_card(record, status='expired', reason='expired')
        return True

    def prune_expired(self, session_id: str | None = None) -> bool:
        """Synchronously expire any past-TTL pending handoffs (safe to call under service.lock)."""
        dirty: set[str] = set()
        for record in list(self._records.values()):
            if session_id and record.get('sessionId') != session_id:
                continue
            if record.get('state') == 'pending_approval' and self._expire_if_needed(record):
                dirty.add(record['sessionId'])
        if dirty:
            self.service._publish_changes(sessions=dirty)
            return True
        return False

    def _effective_state(self, record: dict[str, Any]) -> str:
        """Truthful outward state: a non-in-flight 'delivering' row is always 'unknown'."""
        state = record['state']
        if state == 'delivering' and record['requestId'] not in self._in_flight:
            return 'unknown'
        return state

    def _resolve_session_id(self, args: dict[str, Any], origin: str, caller_session_id: str | None) -> str:
        sid = args.get('sessionId') or caller_session_id or self.service.state.get('selectedSessionId')
        if not sid:
            raise AppError('Select or specify a session for provider handoff.', 400)
        if origin == 'agent' and caller_session_id and sid != caller_session_id:
            raise AppError('Provider handoff requests belong to the calling conversation.', 403)
        self.service._session(sid)
        return sid

    async def dispatch(
        self,
        action: str,
        args: dict[str, Any],
        origin: str,
        command_id: str | None,
        caller_session_id: str | None,
        *,
        admission_check: Any = None,
    ) -> dict[str, Any]:
        if callable(admission_check):
            admission_check()
        if action == 'providerHandoff.request':
            return await self._request(args, origin, command_id, caller_session_id)
        if action == 'providerHandoff.status':
            return await self._status(args, origin, caller_session_id)
        raise AppError(f'Unknown provider handoff action {action!r}.', 400)

    def _check_idempotent_existing(
        self,
        request_id: str,
        intent_hash: str,
        session_id: str,
    ) -> dict[str, Any] | None:
        existing = self._records.get(request_id)
        if existing is None:
            return None
        if self._expire_if_needed(existing):
            self.service._publish_changes(sessions={existing['sessionId']})
        if existing.get('intentHash') != intent_hash or existing.get('sessionId') != session_id:
            raise AppError(
                'A different provider handoff already used this requestId. Use a new requestId for a new handoff.',
                409,
                code='handoff_request_conflict',
            )
        eff = self._effective_state(existing)
        out: dict[str, Any] = {
            'accepted': True,
            'duplicate': True,
            'result': _receipt(existing, effective_state=eff),
        }
        if eff == 'pending_approval':
            out['approvalId'] = f'{APPROVAL_PREFIX}{request_id}'
            out['requestHash'] = existing.get('requestHash')
        return out

    def _save_windows_unavailable(
        self,
        request_id: str,
        sid: str,
        intent_hash: str,
        canonical_target: str,
        secret_name: str,
    ) -> dict[str, Any]:
        now = self._now()
        record = {
            'requestId': request_id,
            'sessionId': sid,
            'intentHash': intent_hash,
            'target': canonical_target,
            'secretName': secret_name,
            'deliveryMode': None,
            'providerLabel': None,
            'state': 'unavailable',
            'reason': 'windows_acl_not_implemented',
            'createdAt': now,
            'updatedAt': now,
            'expiresAt': now,
        }
        self._store_record(record)
        return {'accepted': True, 'duplicate': False, 'result': _receipt(record)}

    async def _request(
        self,
        args: dict[str, Any],
        origin: str,
        command_id: str | None,
        caller_session_id: str | None,
    ) -> dict[str, Any]:
        target_arg = args['target']
        provider_family = args.get('providerFamily')
        include_ambient = bool(args.get('includeAmbientEnv', False))
        if include_ambient and origin != 'ui':
            raise AppError(
                'Only the authenticated owner can opt into ambient process environment credentials.',
                403,
                code='owner_consent_required',
            )

        raw_rid = args.get('requestId')
        request_id = (raw_rid.strip() if isinstance(raw_rid, str) and raw_rid.strip() else uuid.uuid4().hex)
        if len(request_id) > 64 or ':' in request_id or '\x00' in request_id:
            raise AppError('Invalid provider handoff requestId (must be <= 64 chars without colons).', 400)

        kind, slug, secret_name = parse_target_id(target_arg)
        canonical_target = f'{kind}:{slug}'

        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            intent_hash = _intent_hash(sid, canonical_target, provider_family, include_ambient)
            dup = self._check_idempotent_existing(request_id, intent_hash, sid)
            if dup is not None:
                return dup

            if is_windows_platform():
                return self._save_windows_unavailable(request_id, sid, intent_hash, canonical_target, secret_name)

            target = inspect_target(canonical_target)
            eligible, ineligible = discover_connections(
                target_display_name=target.display_name,
                provider_family=provider_family,
                include_ambient=include_ambient,
            )

            now = self._now()
            if not eligible:
                record = {
                    'requestId': request_id,
                    'sessionId': sid,
                    'intentHash': intent_hash,
                    'target': target.target_id,
                    'targetDisplayName': target.display_name,
                    'secretName': target.secret_name,
                    'deliveryMode': target.delivery_mode,
                    'replacesExisting': target.replaces_existing,
                    'includeAmbientEnv': include_ambient,
                    'providerLabel': None,
                    'state': 'unavailable',
                    'reason': 'no_eligible_static_api_key',
                    'ineligible': ineligible,
                    'createdAt': now,
                    'updatedAt': now,
                    'expiresAt': now,
                }
                self._store_record(record)
                return {
                    'accepted': True,
                    'duplicate': False,
                    'result': _receipt(record),
                    'ineligible': ineligible,
                }

            record = {
                'requestId': request_id,
                'sessionId': sid,
                'intentHash': intent_hash,
                'target': target.target_id,
                'targetDisplayName': target.display_name,
                'secretName': target.secret_name,
                'deliveryMode': target.delivery_mode,
                'replacesExisting': target.replaces_existing,
                'includeAmbientEnv': include_ambient,
                'options': eligible,
                'ineligible': ineligible,
                'providerLabel': None,
                'state': 'pending_approval',
                'reason': None,
                'tempFileName': None,
                'createdAt': now,
                'updatedAt': now,
                'expiresAt': now + HANDOFF_TTL_SECONDS,
            }
            session = self.service._session(sid)
            card = _approval_card(record)
            request_hash = self._compute_request_hash(record)
            record['requestHash'] = request_hash
            card['requestHash'] = request_hash
            self._store_record(record)

            session.setdefault('approvals', []).append(card)
            self.service._publish_changes(sessions={sid})
            self._schedule_expiry(record)
            return {
                'accepted': True,
                'duplicate': False,
                'approvalId': card['id'],
                'requestHash': request_hash,
                'result': _receipt(record),
            }

    async def _status(
        self,
        args: dict[str, Any],
        origin: str,
        caller_session_id: str | None,
    ) -> dict[str, Any]:
        request_id = args['requestId'].strip()
        async with self.service.lock:
            sid = self._resolve_session_id(args, origin, caller_session_id)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Provider handoff request not found.', 404)
            if self._expire_if_needed(record):
                self.service._publish_changes(sessions={sid})
            eff = self._effective_state(record)
            return {'accepted': True, 'result': _receipt(record, effective_state=eff)}

    def _validate_decision_preconditions(
        self,
        args: dict[str, Any],
        origin: str,
        session: dict[str, Any],
        record: dict[str, Any],
    ) -> None:
        if origin != 'ui':
            raise AppError(
                'Provider handoff consent requires the authenticated owner UI and cannot be decided by an agent or Full access.',
                403,
                code='owner_consent_required',
            )
        expected_hash = args.get('expectedRequestHash')
        if not isinstance(expected_hash, str) or not expected_hash.strip():
            raise AppError(
                'Provider handoff approval requires expectedRequestHash binding.',
                409,
                code='missing_request_hash',
            )
        if expected_hash != record.get('requestHash'):
            raise AppError(
                'Provider handoff approval hash does not match the current consent card.',
                409,
                code='stale_request_hash',
            )
        if self._expire_if_needed(record):
            self.service._publish_changes(sessions={session['id']})
            raise AppError(
                'Provider handoff request expired; request a new handoff for fresh owner consent.',
                409,
                code='handoff_expired',
            )

    def _verify_live_binding(
        self,
        record: dict[str, Any],
        option_id: str,
    ) -> tuple[Any, Any]:
        """Re-inspect target and re-resolve credential, failing closed on ANY drift (LH5/LH6)."""
        approved_opt = next((o for o in record.get('options', []) if o['optionId'] == option_id), None)
        if approved_opt is None:
            raise AppError(
                f'Option {option_id!r} was not offered on this consent card.',
                400,
                code='invalid_handoff_option',
            )

        live_target = inspect_target(record['target'])
        if (
            live_target.secret_name != record.get('secretName')
            or live_target.delivery_mode != record.get('deliveryMode')
            or live_target.replaces_existing != bool(record.get('replacesExisting'))
        ):
            raise AppError(
                'Target state, delivery mode, or replacement status changed since the consent card was shown. '
                'Request a new handoff for fresh owner consent.',
                409,
                code='handoff_state_changed',
            )

        resolved = resolve_secret_for_option(
            option_id,
            include_ambient=bool(record.get('includeAmbientEnv', False)),
        )
        if (
            resolved.credential_digest != approved_opt.get('credentialDigest')
            or resolved.provider_label != approved_opt.get('providerLabel')
            or resolved.source_kind != approved_opt.get('sourceKind')
            or resolved.module != approved_opt.get('module')
        ):
            raise AppError(
                'The selected provider credential changed since the consent card was shown. '
                'Request a new handoff for fresh owner consent.',
                409,
                code='handoff_credential_changed',
            )
        return live_target, resolved

    def _select_option_id(self, record: dict[str, Any], args: dict[str, Any]) -> str:
        option_id = args.get('optionId')
        if not option_id:
            options = record.get('options') or []
            if len(options) == 1:
                return options[0]['optionId']
            raise AppError(
                'Select which eligible provider connection to hand off (optionId).',
                400,
                code='missing_handoff_option',
            )
        return str(option_id)

    def _commit_terminal_or_unknown(
        self,
        session: dict[str, Any],
        record: dict[str, Any],
        *,
        card_status: str,
    ) -> dict[str, Any]:
        """Commit terminal outcome; if persistence fails post-delivery, report truthful unknown."""
        try:
            self._store_record(record)
            self._update_session_card(record, status=card_status, reason=record.get('reason'))
            self.service._publish_changes(sessions={session['id']})
            return _receipt(record)
        except Exception:
            try:
                self.service.db.rollback()
            except Exception:
                pass
            record['state'] = 'unknown'
            record['reason'] = 'post_commit_persistence_failed'
            record['updatedAt'] = self._now()
            self._records[record['requestId']] = record
            # Best-effort durable write of 'unknown'; even if this fails, Phase 1 already
            # durably committed 'delivering' to SQLite so status/retries/restart all report 'unknown'.
            try:
                self._store_record(record)
            except Exception:
                pass
            self._update_session_card(record, status='unknown', reason='post_commit_persistence_failed')
            return _receipt(record, effective_state='unknown')

    async def decide(
        self,
        args: dict[str, Any],
        origin: str,
        command_id: str | None,
        include_state: bool = True,
        *,
        admission_check: Any = None,
    ) -> dict[str, Any]:
        """Handle user-only ``approval.respond`` for ``provider-handoff:<requestId>``."""
        if callable(admission_check):
            admission_check()
        approval_id = str(args['id'])
        if not approval_id.startswith(APPROVAL_PREFIX):
            raise AppError('Not a provider handoff approval ID.', 400)
        request_id = approval_id[len(APPROVAL_PREFIX):]
        decision = args['decision']

        # --- Phase 1: validate & commit durable 'delivering' BEFORE releasing lock ---
        async with self.service.lock:
            sid = args.get('sessionId') or self.service.state.get('selectedSessionId')
            if not sid:
                raise AppError('No session selected.', 400)
            session = self.service._session(sid)
            record = self._records.get(request_id)
            if record is None or record.get('sessionId') != sid:
                raise AppError('Provider handoff approval not found.', 404)

            if record['state'] == 'delivering':
                if request_id in self._in_flight:
                    raise AppError(
                        'Provider handoff delivery is already in progress.',
                        409,
                        code='handoff_in_progress',
                    )
                receipt = _receipt(record, effective_state='unknown')
                return {
                    'accepted': True,
                    'duplicate': True,
                    'result': receipt,
                    **({'state': self.service.browser_state()} if include_state else {}),
                }

            if record['state'] in TERMINAL_STATES:
                if command_id and record.get('decisionCommandId') == command_id:
                    return {
                        'accepted': True,
                        'duplicate': True,
                        'result': _receipt(record),
                        **({'state': self.service.browser_state()} if include_state else {}),
                    }
                raise AppError(
                    f'Provider handoff already resolved ({record["state"]}). Create a new requestId for a new handoff.',
                    409,
                    code='handoff_already_resolved',
                )

            self._validate_decision_preconditions(args, origin, session, record)

            if decision in {'deny', 'reject'}:
                self._cancel_timer(request_id)
                record['state'] = 'declined'
                record['reason'] = 'owner_declined'
                record['decisionCommandId'] = command_id
                record['updatedAt'] = self._now()
                self._store_record(record)
                self._update_session_card(record, status='deny', reason='owner_declined')
                self.service._publish_changes(sessions={sid})
                return {
                    'accepted': True,
                    'result': _receipt(record),
                    **({'state': self.service.browser_state()} if include_state else {}),
                }

            option_id = self._select_option_id(record, args)
            live_target, resolved = self._verify_live_binding(record, option_id)
            temp_name = make_temp_filename(request_id) if live_target.delivery_mode == 'private-file' else None

            self._cancel_timer(request_id)
            record['state'] = 'delivering'
            record['selectedOptionId'] = option_id
            record['providerLabel'] = resolved.provider_label
            record['tempFileName'] = temp_name
            record['decisionCommandId'] = command_id
            record['updatedAt'] = self._now()
            self._store_record(record)
            self._in_flight.add(request_id)

        # --- Phase 2: execute target I/O outside service.lock without blocking the event loop ---
        delivery_outcome = 'unknown'
        delivery_reason: str | None = 'delivery_interrupted'
        try:
            await asyncio.to_thread(deliver_secret, live_target, resolved.secret_value, temp_name=temp_name)
            delivery_outcome = 'granted'
            delivery_reason = None
        except HandoffUncertainError as exc:
            delivery_outcome = 'unknown'
            delivery_reason = exc.reason
        except AppError as exc:
            delivery_outcome = 'failed'
            delivery_reason = exc.code or 'delivery_failed'
        finally:
            # --- Phase 3: record terminal outcome under service.lock ---
            async with self.service.lock:
                self._in_flight.discard(request_id)
                record['state'] = delivery_outcome
                record['reason'] = delivery_reason
                if delivery_outcome in {'granted', 'failed'}:
                    record['tempFileName'] = None
                record['updatedAt'] = self._now()
                card_status = 'allow' if delivery_outcome == 'granted' else delivery_outcome
                receipt = self._commit_terminal_or_unknown(session, record, card_status=card_status)

        return {
            'accepted': True,
            'result': receipt,
            **({'state': self.service.browser_state()} if include_state else {}),
        }
