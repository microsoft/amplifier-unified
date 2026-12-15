"""Authenticated, conversation-bound owner notices, not arbitrary host actions."""
from __future__ import annotations

import hashlib
import json
import re
import time

from aiohttp import web
from .errors import AppError


async def ingest(owner, access, value):
    if not isinstance(value, dict) or set(value) - {'requestId', 'kind', 'title', 'content', 'options'}:
        raise ValueError('Use the typed owner-outbox item schema.')
    identity, kind = value.get('requestId'), value.get('kind')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', identity):
        raise ValueError('Use a stable owner-outbox requestId (up to 100 characters).')
    if kind not in {'briefing', 'decision', 'interrupt', 'fyi'}:
        raise ValueError('Use briefing, decision, interrupt or fyi.')
    if not all(isinstance(value.get(key), str) and value[key].strip()
               and len(value[key]) <= limit for key, limit in (('title', 200), ('content', 100_000))):
        raise ValueError('Provide a title (up to 200 characters) and content (up to 100,000).')
    service = owner.service
    async with service.lock:
        owner.require(access, 'externalOutbox')
        session = service._session(access.session_id)
        from .shared_conversation import is_shared
        if is_shared(session):
            raise PermissionError('Owner outbox requires a direct, private assistant conversation.')
        key = hashlib.sha256(json.dumps([access.session_id, access.participant, identity]).encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
        service.db.execute('CREATE TABLE IF NOT EXISTS external_outbox_receipts (id TEXT PRIMARY KEY, fingerprint TEXT, receipt TEXT)')
        saved = service.db.execute('SELECT fingerprint,receipt FROM external_outbox_receipts WHERE id=?', (key,)).fetchone()
        if saved:
            if saved[0] != fingerprint:
                raise ValueError('This owner-outbox requestId already has different content. Nothing changed.')
            return json.loads(saved[1])
        rows = session.setdefault('ownerOutbox', [])
        if len(rows) >= 32:
            raise ValueError('This conversation has reached its 32-item owner-outbox limit.')
        # Keep notices separate from ACP turns: intake never starts a prompt or
        # claims agent work completed. Existing Questions owns decision answers.
        receipt = {'id': key, 'kind': kind, 'sessionId': session['id'],
                   'participantId': access.participant, 'status': 'retained'}
        if kind == 'decision':
            owner.require(access, 'externalQuestions')
            if sum(q['status'] == 'pending' for q in service.questions.store.all(session['id'])) >= 32:
                raise ValueError('Resolve an existing decision card before adding another.')
            record = service.questions._new({
                'sessionId': session['id'], 'prompt': value['title'], 'dependency': value['content'],
                'options': value.get('options', []), 'required': True}, 'agent', None)
            record['createdBy'].update(conversationId=session['id'], participantId=access.participant)
            service.questions.store.put(record)
            receipt['questionId'] = record['id']
        message = service._message(session, 'assistant', value['content'], 'owner_outbox',
            participantId=access.participant, ownerOutboxId=key, title=value['title'],
            outboxKind=kind)
        receipt['messageId'] = message['id']
        rows.append({**receipt, 'title': value['title'], 'at': time.time()})
        service.db.execute('INSERT INTO external_outbox_receipts VALUES (?,?,?)',
                           (key, fingerprint, json.dumps(receipt)))
        service._publish_changes(sessions={session['id']})
        return receipt


async def post(request, owner):
    try:
        access = await owner.authorize(request)
        if request.headers.get('Origin'):
            expected = owner._source(access.session_id, access.participant)['origin']
            if request.headers['Origin'] != expected:
                raise PermissionError('Origin does not match the scoped conversation endpoint.')
        body = await request.read()
        if len(body) > 128_000:
            return web.json_response({'error': 'Owner-outbox item is too large.'}, status=413)
        value = await ingest(owner, access, json.loads(body))
        return web.json_response(value, headers={'Cache-Control': 'no-store'})
    except (ValueError, UnicodeError):
        return web.json_response({'error': 'Invalid owner-outbox item or conflicting requestId.'}, status=400)
    except PermissionError:
        return web.json_response({'error': 'This owner-outbox capability is disabled or revoked.'}, status=403)
    except AppError:
        return web.json_response({'error': 'This owner-outbox capability is unavailable.'}, status=403)