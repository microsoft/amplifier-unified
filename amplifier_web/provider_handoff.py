"""Consent-scoped one-time static API key handoff manager (U-5, LH5–LH7).

Routes every credential handoff through Amplifier's existing user-only approval
owner (`approval.respond` with id prefix `provider-handoff:`), with:
- Mandatory `expectedRequestHash` binding (missing or stale hashes rejected).
- Hard Full-access fence (never auto-approved by Full access, agents, or reusable scopes).
- Registered target seams only (Vigil + Agent Instance first; POSIX-first `0600`,
  truthful `unavailable` on Windows).
- Zero secret leakage in prompts, tool args/results, cards, logs, transcripts, or SQLite.
- Idempotent `requestId` receipts and truthful `unknown` post-commit uncertainty.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

from .errors import AppError
from .provider_handoff_targets import (
    HandoffUncertainError,
    deliver_secret,
    discover_connections,
    inspect_target,
    is_windows_platform,
    parse_target_id,
    resolve_secret_for_option,
)

APPROVAL_PREFIX = 'provider-handoff:'
DEFAULT_TTL_SECONDS = 900  # 15 minutes


def definitions(schema, string):
    return {
        'providerHandoff.request': (
            'Request a one-time owner-consented static API key copy into a registered local Vigil or Agent Instance target. Never auto-approved by Full access.',
            schema(
                {
                    'sessionId': string(200),
                    'target': {**string(120), 'minLength': 1},
                    'secretName': string(64),
                    'preferredProvider': string(100),
                    'purpose': string(500),
                    'requestId': string(128),
                    'allowAmbientEnv': {'type': 'boolean'},
                },
                ['sessionId', 'target'],
            ),
        ),
        'providerHandoff.status': (
            'Read the non-sensitive receipt of a provider credential handoff without re-delivering.',
            schema({'sessionId': string(200), 'requestId': string(128)}, ['sessionId']),
        ),
    }


def _canonical_hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _public_receipt(record: dict) -> dict:
    return {
        'requestId': record['requestId'],
        'state': record['state'],
        'providerLabel': record.get('providerLabel'),
        'target': record['target'],
        'deliveryMode': record.get('deliveryMode'),
    }


def _build_disclosure(spec_label: str, secret_name: str, replaces_existing: bool, delivery_mode: str) -> dict:
    return {
        'deliveryModel': 'one-time-static-key-copy',
        'deliveryMode': delivery_mode,
        'targetLabel': spec_label,
        'secretName': secret_name,
        'replacesExisting': replaces_existing,
        'runtimeCoupling': 'none',
        'isolationNotice': (
            'This copies only the selected static API key and grants no access to other Amplifier keys, '
            'chats, or settings via this interface. Filesystem permissions alone do not isolate processes '
            'sharing the same OS user account.'
        ),
        'revocationNotice': (
            'The target will hold an independent copy of this key. Revoking access requires rotating or '
            'revoking the key at the AI provider.'
        ),
    }


def _build_approval_card(record: dict) -> dict:
    purpose_text = record.get('purpose') or f"Configure AI provider access for {record['targetLabel']}."
    return {
        'id': APPROVAL_PREFIX + record['requestId'],
        'kind': 'provider-handoff',
        'status': 'pending',
        'title': f"Share a static API key with {record['targetLabel']}?",
        'prompt': f'Provided by the assistant: {purpose_text}',
        'requestHash': record['requestHash'],
        'expiresAt': record['expiresAt'],
        'options': ['allow', 'deny'],
        'eligibleConnections': copy.deepcopy(record['eligibleConnections']),
        'ineligibleConnections': copy.deepcopy(record['ineligibleConnections']),
        'details': {
            'Target': f"{record['targetLabel']} ({record['target']}, secret: {record['secretName']})",
            'Credential class': 'Static API key (one-time copy; zero runtime coupling)',
            'Replaces existing secret': 'Yes' if record['replacesExisting'] else 'No',
            'Purpose (provided by the assistant)': purpose_text,
            'Trust & isolation': record['disclosure']['isolationNotice'],
            'Revocation': record['disclosure']['revocationNotice'],
        },
    }


class ProviderHandoffs:
    def __init__(self, service, *, clock=time.time, data_home: Path | None = None):
        self.service = service
        self.clock = clock
        self.data_home = data_home
        self.service.db.execute(
            'CREATE TABLE IF NOT EXISTS provider_handoffs (id TEXT PRIMARY KEY, value TEXT NOT NULL)'
        )
        self._expire_pending_on_restart()

    def _expire_pending_on_restart(self) -> None:
        rows = self.service.db.execute('SELECT id, value FROM provider_handoffs').fetchall()
        changed = False
        now = self.clock()
        for identity, raw in rows:
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if record.get('state') != 'pending_approval':
                continue
            record.update(state='failed', endedAt=now, reason='host_restarted')
            self.service.db.execute(
                'UPDATE provider_handoffs SET value=? WHERE id=?',
                (json.dumps(record, allow_nan=False), identity),
            )
            changed = True
        if changed:
            self.service.db.commit()
        for session in self.service._state.get('sessions', []):
            for card in session.get('approvals', []):
                if str(card.get('id', '')).startswith(APPROVAL_PREFIX) and card.get('status') == 'pending':
                    card['status'] = 'failed'
                    card['resolutionReason'] = 'host_restarted'

    def _load(self, request_id: str) -> dict | None:
        row = self.service.db.execute(
            'SELECT value FROM provider_handoffs WHERE id=?',
            (request_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, record: dict) -> None:
        encoded = json.dumps(record, allow_nan=False)
        self.service.db.execute(
            'INSERT OR REPLACE INTO provider_handoffs (id, value) VALUES (?, ?)',
            (record['requestId'], encoded),
        )

    def _sync_approval_card(self, session: dict, record: dict) -> None:
        approval_id = APPROVAL_PREFIX + record['requestId']
        for card in session.get('approvals', []):
            if card.get('id') == approval_id:
                card['status'] = (
                    'allow' if record['state'] == 'granted'
                    else 'deny' if record['state'] == 'declined'
                    else record['state']
                )
                if record.get('reason'):
                    card['resolutionReason'] = record['reason']
                return

    def _commit_terminal(self, session: dict, record: dict, *, committed_to_target: bool = False) -> dict:
        try:
            self._save(record)
            self._sync_approval_card(session, record)
            self.service.db.commit()
        except BaseException:
            try:
                self.service.db.rollback()
            except Exception:
                pass
            if committed_to_target:
                return _public_receipt({**record, 'state': 'unknown', 'reason': 'receipt_commit_failed'})
            raise
        self.service._publish_changes(sessions={session['id']})
        return _public_receipt(record)

    def _reconcile_expiry(self, session: dict, record: dict) -> bool:
        if record['state'] != 'pending_approval' or self.clock() <= record['expiresAt']:
            return False
        record.update(state='failed', endedAt=self.clock(), reason='expired')
        self._commit_terminal(session, record)
        return True

    def request_hash(self, approval_id: str) -> str:
        record = self._load(approval_id.removeprefix(APPROVAL_PREFIX))
        if record is None:
            raise AppError('This provider handoff request was not found.', 404)
        return record['requestHash']

    async def dispatch(self, action: str, args: dict, origin: str, command_id: str | None = None, caller: str | None = None) -> dict:
        sid = args.get('sessionId') or caller or self.service.state.get('selectedSessionId')
        if origin == 'agent' and (not caller or sid != caller):
            raise AppError('Provider handoff actions must target the calling conversation.', 403)
        if not sid:
            raise AppError('Choose a conversation first.', 409)
        if action == 'providerHandoff.status':
            return await self._status(sid, args.get('requestId'))
        if action == 'providerHandoff.request':
            return await self._request(sid, args, origin, command_id)
        raise AppError(f'Unknown provider handoff action: {action}', 404)

    async def _status(self, sid: str, request_id: str | None) -> dict:
        async with self.service.lock:
            session = self.service._session(sid, hydrate=False)
            if request_id:
                record = self._load(request_id)
                if record is None or record.get('sessionId') != sid:
                    raise AppError('Provider handoff request not found in this conversation.', 404)
                self._reconcile_expiry(session, record)
                return {'accepted': True, 'effects': [], 'result': _public_receipt(record)}
            rows = self.service.db.execute('SELECT value FROM provider_handoffs').fetchall()
            items = []
            for (raw,) in rows:
                rec = json.loads(raw)
                if rec.get('sessionId') == sid:
                    self._reconcile_expiry(session, rec)
                    items.append(_public_receipt(rec))
            return {'accepted': True, 'effects': [], 'result': {'items': items}}

    def _duplicate_response(self, session: dict, existing: dict, intent_hash: str) -> dict:
        if existing.get('intentHash') != intent_hash:
            raise AppError(
                'This requestId belongs to a different provider handoff request.',
                409,
                code='handoff_request_conflict',
            )
        self._reconcile_expiry(session, existing)
        extra = (
            {'approvalId': APPROVAL_PREFIX + existing['requestId'], 'requestHash': existing['requestHash']}
            if existing['state'] == 'pending_approval'
            else {}
        )
        return {'accepted': True, 'duplicate': True, 'effects': [], 'result': _public_receipt(existing), **extra}

    def _save_windows_unavailable(self, request_id: str, sid: str, intent_hash: str, target: str, secret_name: str) -> dict:
        now = self.clock()
        record = {
            'requestId': request_id,
            'sessionId': sid,
            'intentHash': intent_hash,
            'requestHash': intent_hash,
            'state': 'unavailable',
            'providerLabel': None,
            'target': target,
            'secretName': secret_name,
            'deliveryMode': None,
            'createdAt': now,
            'endedAt': now,
            'reason': 'windows_acl_unsupported',
        }
        self._save(record)
        self.service.db.commit()
        return {'accepted': True, 'effects': [], 'result': _public_receipt(record)}

    async def _request(self, sid: str, args: dict, origin: str, command_id: str | None) -> dict:
        kind, slug, secret_name = parse_target_id(args['target'], args.get('secretName'))
        canonical_target = f'{kind}:{slug}'
        request_id = str(args.get('requestId') or command_id or uuid.uuid4())
        purpose = str(args.get('purpose') or '').strip()[:500]
        preferred = str(args.get('preferredProvider') or '').strip()[:100] or None
        allow_ambient = args.get('allowAmbientEnv') is True
        intent_hash = _canonical_hash({
            'sessionId': sid,
            'target': canonical_target,
            'secretName': secret_name,
            'preferredProvider': preferred,
            'purpose': purpose,
            'allowAmbientEnv': allow_ambient,
        })

        async with self.service.lock:
            session = self.service._session(sid, hydrate=False)
            existing = self._load(request_id)
            if existing is not None:
                return self._duplicate_response(session, existing, intent_hash)
            if is_windows_platform():
                return self._save_windows_unavailable(request_id, sid, intent_hash, canonical_target, secret_name)

            spec = inspect_target(canonical_target, secret_name, data_home=self.data_home)
            eligible, ineligible = discover_connections(
                session['workspace'],
                spec.label,
                preferred_provider=preferred,
                allow_ambient_env=allow_ambient,
            )
            disclosure = _build_disclosure(spec.label, spec.secret_name, spec.replaces_existing, spec.delivery_mode)
            now = self.clock()
            req_hash = _canonical_hash({
                'requestId': request_id,
                'sessionId': sid,
                'target': spec.target_id,
                'secretName': spec.secret_name,
                'deliveryMode': spec.delivery_mode,
                'replacesExisting': spec.replaces_existing,
                'purpose': purpose,
                'allowAmbientEnv': allow_ambient,
                'eligibleConnections': eligible,
                'disclosure': disclosure,
            })
            record = {
                'requestId': request_id,
                'sessionId': sid,
                'workspace': session['workspace'],
                'intentHash': intent_hash,
                'requestHash': req_hash,
                'state': 'pending_approval',
                'providerLabel': None,
                'target': spec.target_id,
                'targetLabel': spec.label,
                'secretName': spec.secret_name,
                'deliveryMode': spec.delivery_mode,
                'replacesExisting': spec.replaces_existing,
                'purpose': purpose,
                'allowAmbientEnv': allow_ambient,
                'eligibleConnections': eligible,
                'ineligibleConnections': ineligible,
                'disclosure': disclosure,
                'origin': origin,
                'createdAt': now,
                'expiresAt': now + DEFAULT_TTL_SECONDS,
                'endedAt': None,
            }
            card = _build_approval_card(record)
            session.setdefault('approvals', []).append(card)
            try:
                self._save(record)
                self.service.db.commit()
            except BaseException:
                self.service.db.rollback()
                session['approvals'] = [c for c in session.get('approvals', []) if c.get('id') != card['id']]
                raise
            self.service._publish_changes(sessions={sid})
            return {
                'accepted': True,
                'effects': [],
                'approvalId': card['id'],
                'requestHash': req_hash,
                'result': _public_receipt(record),
            }

    def _validate_decision_envelope(self, args: dict, origin: str) -> tuple[str, str, str]:
        if origin not in {'ui', 'user'}:
            raise AppError(
                'Only the authenticated owner can approve or decline a provider credential handoff.',
                403,
                code='owner_approval_required',
            )
        approval_id = str(args.get('id') or '')
        if not approval_id.startswith(APPROVAL_PREFIX):
            raise AppError('Invalid provider handoff approval ID.', 400)
        expected_hash = args.get('expectedRequestHash')
        if not isinstance(expected_hash, str) or len(expected_hash) != 64:
            raise AppError(
                'Provider credential handoff requires mandatory expectedRequestHash binding.',
                409,
                code='request_hash_required',
            )
        decision = 'allow' if args.get('decision') in {'allow', 'approve'} else 'deny'
        return approval_id.removeprefix(APPROVAL_PREFIX), decision, expected_hash

    def _execute_approved_delivery(self, session: dict, record: dict, option_id: str, command_id: str | None) -> dict:
        try:
            spec = inspect_target(record['target'], record['secretName'], data_home=self.data_home)
            secret_value, provider_label, _ = resolve_secret_for_option(
                record['workspace'],
                option_id,
                allow_ambient_env=record.get('allowAmbientEnv') is True,
            )
        except AppError as exc:
            record.update(
                state='failed', providerLabel=None, deliveryMode=None,
                endedAt=self.clock(), reason=exc.code or 'validation_failed', decisionCommandId=command_id,
            )
            self._commit_terminal(session, record)
            raise

        committed = False
        try:
            delivered_mode = deliver_secret(spec, secret_value)
            committed = True
        except HandoffUncertainError as exc:
            record.update(
                state='unknown', providerLabel=provider_label, deliveryMode=None,
                endedAt=self.clock(), reason=exc.code or 'delivery_unknown', decisionCommandId=command_id,
            )
            receipt = self._commit_terminal(session, record)
            return {'accepted': True, 'effects': [], 'result': receipt}
        except AppError as exc:
            record.update(
                state='failed', providerLabel=provider_label, deliveryMode=None,
                endedAt=self.clock(), reason=exc.code or 'delivery_failed', decisionCommandId=command_id,
            )
            receipt = self._commit_terminal(session, record)
            return {'accepted': True, 'effects': [], 'result': receipt}
        finally:
            secret_value = ''

        record.update(
            state='granted',
            providerLabel=provider_label,
            deliveryMode=delivered_mode,
            endedAt=self.clock(),
            decisionCommandId=command_id,
        )
        receipt = self._commit_terminal(session, record, committed_to_target=committed)
        return {'accepted': True, 'effects': [], 'result': receipt}

    async def decide(self, args: dict, origin: str, command_id: str | None = None, *, admission_check=None) -> dict:
        request_id, decision, expected_hash = self._validate_decision_envelope(args, origin)
        sid = args.get('sessionId') or self.service.state.get('selectedSessionId')

        async with self.service.lock:
            if admission_check is not None:
                admission_check()
            record = self._load(request_id)
            if record is None:
                raise AppError('Provider handoff request was not found.', 404)
            if sid and record['sessionId'] != sid:
                raise AppError('This provider handoff belongs to another conversation.', 409)
            session = self.service._session(record['sessionId'], hydrate=False)
            if self._reconcile_expiry(session, record):
                raise AppError('This provider handoff request expired. Start a new request.', 409, code='handoff_expired')
            if record['state'] != 'pending_approval':
                if command_id and record.get('decisionCommandId') == command_id:
                    return {'accepted': True, 'duplicate': True, 'effects': [], 'result': _public_receipt(record)}
                raise AppError('This provider handoff request is no longer pending.', 409, code='handoff_not_pending')
            if expected_hash != record['requestHash']:
                raise AppError(
                    'The provider handoff request changed. Review the current request before deciding.',
                    409,
                    code='request_hash_mismatch',
                )

            if decision == 'deny':
                record.update(
                    state='declined', providerLabel=None, deliveryMode=None,
                    endedAt=self.clock(), decisionCommandId=command_id,
                )
                receipt = self._commit_terminal(session, record)
                return {'accepted': True, 'effects': [], 'result': receipt}

            option_id = args.get('optionId')
            eligible_ids = {item['optionId'] for item in record.get('eligibleConnections', [])}
            if not isinstance(option_id, str) or option_id not in eligible_ids:
                raise AppError(
                    'Select an eligible static API key connection before approving.',
                    400,
                    code='provider_option_required',
                )
            return self._execute_approved_delivery(session, record, option_id, command_id)
