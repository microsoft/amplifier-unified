"""Authenticated, conversation-bound owner notices, not arbitrary host actions."""
from __future__ import annotations

import asyncio
from contextlib import suppress
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout, web
from .errors import AppError


def outbox_config(value):
    """Private enrollment, never a URL or credential supplied by source content."""
    from .external_instance import origin_url
    if not isinstance(value, dict) or set(value) - {
            'enabled', 'url', 'tokenFile', 'pollIntervalSeconds', 'conversationId'}:
        raise ValueError('Use the typed external outbox configuration.')
    if type(value.get('enabled', False)) is not bool:
        raise ValueError('Outbox enabled must be a boolean.')
    result = {**value, 'enabled': value.get('enabled', False)}
    if value.get('url'):
        try:
            result['url'] = origin_url(value['url'])
        except (AppError, TypeError, ValueError):
            raise ValueError('Outbox URL must be a loopback HTTP or HTTPS origin without credentials.') from None
    token = value.get('tokenFile')
    if token is not None and (not isinstance(token, str) or not Path(token).is_absolute()):
        raise ValueError('Outbox tokenFile must be an absolute private file path.')
    interval = value.get('pollIntervalSeconds', 15)
    if type(interval) is not int or not 1 <= interval <= 3600:
        raise ValueError('Outbox pollIntervalSeconds must be between 1 and 3600.')
    result['pollIntervalSeconds'] = interval
    if 'conversationId' in value and (not isinstance(value['conversationId'], str)
                                      or not 1 <= len(value['conversationId']) <= 200):
        raise ValueError('Choose one exact outbox conversationId.')
    if result['enabled'] and (not result.get('url') or not token):
        raise ValueError('Enabled outbox polling needs url and tokenFile.')
    return result


def _pending(service, session_id, row):
    return bool(row.get('questionId') and
                service.questions.store.get(session_id, row['questionId'])['status'] == 'pending')


def _validate_item(value):
    if not isinstance(value, dict) or set(value) - {
            'requestId', 'kind', 'title', 'content', 'options', 'notify', 'untrusted', 'sourceOutboxId'}:
        raise ValueError('Use the typed owner-outbox item schema.')
    identity, kind = value.get('requestId'), value.get('kind')
    if not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,256}', identity):
        raise ValueError('Use a stable owner-outbox requestId (up to 256 characters).')
    if kind not in {'briefing', 'decision', 'interrupt', 'fyi'}:
        raise ValueError('Use briefing, decision, interrupt or fyi.')
    if not all(isinstance(value.get(key), str) and value[key].strip()
               and len(value[key]) <= limit for key, limit in (('title', 500), ('content', 100_000))):
        raise ValueError('Provide a title (up to 500 characters) and content (up to 100,000).')
    for flag in ('notify', 'untrusted'):
        if flag in value and type(value[flag]) is not bool:
            raise ValueError('Outbox notify and untrusted must be booleans.')
    if 'sourceOutboxId' in value and (type(value['sourceOutboxId']) not in (str, int)
                                     or not 1 <= len(str(value['sourceOutboxId'])) <= 100):
        raise ValueError('Use a short sourceOutboxId.')
    options = value.get('options', [])
    if (not isinstance(options, list) or len(options) > 12
            or any(not isinstance(option, dict) or set(option) != {'id', 'label'}
                   or not all(isinstance(option[key], str) and option[key].strip()
                              and len(option[key]) <= limit for key, limit in (('id', 100), ('label', 1000)))
                   for option in options)):
        raise ValueError('Use at most 12 typed decision options with short IDs and labels.')


async def ingest(owner, access, value, *, bridge=None):
    _validate_item(value)
    identity, kind = value['requestId'], value['kind']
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
            # Poll replies contain mutable delivery/quiet-hour flags. A trusted
            # enrollment replay is observation of the same immutable source id.
            if saved[0] != fingerprint and bridge is None:
                raise ValueError('This owner-outbox requestId already has different content. Nothing changed.')
            return json.loads(saved[1])
        rows = session.setdefault('ownerOutbox', [])
        # The transcript retains older notices. Only unresolved decisions reserve
        # a slot forever; a daily briefing must not brick intake after a month.
        active = [row for row in rows if _pending(service, session['id'], row)]
        if len(active) >= 32:
            raise ValueError('Resolve an existing decision card before adding another.')
        keep = {row['id'] for row in active}
        candidates = sorted((row for row in rows if row['id'] not in keep),
                            key=lambda row: (row.get('status') not in {'acked', 'resolved'}, row['at']))
        evicted = {row['id'] for row in candidates[:max(0, len(rows) - 31)]}
        # Keep notices separate from ACP turns: intake never starts a prompt or
        # claims agent work completed. Existing Questions owns decision answers.
        receipt = {'id': key, 'kind': kind, 'sessionId': session['id'],
                   'participantId': access.participant, 'status': 'retained'}
        metadata = {'notify': value.get('notify', True), 'untrusted': value.get('untrusted', False)}
        if 'sourceOutboxId' in value:
            metadata['sourceOutboxId'] = value['sourceOutboxId']
        if kind == 'decision':
            owner.require(access, 'externalQuestions')
            if sum(q['status'] == 'pending' for q in service.questions.store.all(session['id'])) >= 32:
                raise ValueError('Resolve an existing decision card before adding another.')
            record = service.questions._new({
                'sessionId': session['id'], 'prompt': value['title'], 'dependency': value['content'],
                'options': value.get('options', []), 'required': True}, 'agent', None)
            record['createdBy'].update(conversationId=session['id'], participantId=access.participant)
            record.update(ownerOutboxId=key, **metadata)
            if bridge:
                record['outboxBridge'] = bridge
                record['allowFreeText'] = False
            service.questions.store.put(record)
            service.questions.sync({session['id']})
            receipt['questionId'] = record['id']
        message = service._message(session, 'assistant', value['content'], 'owner_outbox',
            participantId=access.participant, ownerOutboxId=key, title=value['title'],
            outboxKind=kind, **metadata)
        receipt['messageId'] = message['id']
        rows[:] = [row for row in rows if row['id'] not in evicted]
        rows.append({**receipt, **metadata, 'title': value['title'], 'at': time.time(),
                     **({'outboxBridge': bridge} if bridge else {})})
        service.db.execute('INSERT INTO external_outbox_receipts VALUES (?,?,?)',
                           (key, fingerprint, json.dumps(receipt)))
        service._publish_changes(sessions={session['id']})
        return receipt


def queue_callback(service, bridge, action, payload=None, question_id=None):
    """Called inside the human action transaction. No network or new authority."""
    service.db.execute(
        'INSERT INTO external_outbox_callbacks VALUES (?,?,?,?,?,?,?) '
        'ON CONFLICT(binding,item_id) DO UPDATE SET action=excluded.action,payload=excluded.payload,'
        'question_id=COALESCE(excluded.question_id,external_outbox_callbacks.question_id)',
        (bridge['binding'], str(bridge['itemId']), bridge['agentId'], bridge['sessionId'],
         action, json.dumps(payload or {}), question_id))


def acknowledge(service, session_id, identity):
    session = service._session(session_id)
    for row in session.get('ownerOutbox', []):
        if row['id'] == identity and row['kind'] != 'decision':
            if row.get('outboxBridge'):
                queue_callback(service, row['outboxBridge'], 'ack')


class OutboxPoller:
    """One cancellable host task; durable cursor and idempotent callback obligations.

    Offline sources back off independently. Only fixed ack/resolve operations retry;
    neither a callback nor an ingested notice starts a model turn or WorkIQ write.
    """
    def __init__(self, service):
        self.service = service
        self.task = None
        self.due, self.failures = {}, {}
        self.lock = asyncio.Lock()
        service.db.execute('CREATE TABLE IF NOT EXISTS external_outbox_cursors '
                           '(binding TEXT PRIMARY KEY, agent_id TEXT, session_id TEXT, cursor INTEGER NOT NULL)')
        service.db.execute('CREATE TABLE IF NOT EXISTS external_outbox_callbacks '
                           '(binding TEXT, item_id TEXT, agent_id TEXT, session_id TEXT, action TEXT, '
                           'payload TEXT, question_id TEXT, PRIMARY KEY(binding,item_id))')

    def start(self):
        if self.task is None and not self.service.closed:
            self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    def enrollment(self, agent_id):
        from .acp_participant import endpoint
        selected = endpoint(self.service.server_config, agent_id)
        config = outbox_config(selected.get('outbox', {}))
        if not config['enabled'] or not selected.get('externalOutbox'):
            raise PermissionError('Outbox polling disabled.')
        # Endpoint/config edits fence in-flight polls and callbacks. Renames and
        # poll cadence changes do not reset a source's cursor.
        from .external_conversation import source_identity
        binding = hashlib.sha256(json.dumps([
            agent_id, source_identity(selected), config['url'], config['tokenFile'], config.get('conversationId')
        ]).encode()).hexdigest()
        return selected, config, binding

    def require(self, access, capability):
        selected, _, binding = self.enrollment(access.participant)
        session = self.service._session(access.session_id)
        self.service.external_conversations.selected(session, access.participant)
        if (self.service.closed or session.get('archived') or session.get('historyReadOnlyReason')
                or session.get('historyManaged')
                or session.get('ownership', {}).get('status') in {
                    'blocked', 'yielding', 'yielded', 'yield-failed', 'taking-over'}
                or binding != access.source['binding'] or not selected.get(capability)):
            raise PermissionError('Outbox enrollment changed or revoked.')

    def bind(self, selected, config, binding):
        from .external_canvas import Access
        service = self.service
        saved = service.db.execute('SELECT session_id,cursor FROM external_outbox_cursors WHERE binding=?',
                                   (binding,)).fetchone()
        sid = config.get('conversationId') or (saved[0] if saved else None)
        if sid:
            session = service._session(sid)
        else:
            # Enrollment explicitly enables a dedicated private assistant inbox.
            # Do not navigate a client, borrow an arbitrary selected chat or attach ACP.
            session = service._new_session({'externalAgentId': selected['id'],
                'workspace': service.default_workspace, 'title': selected['label'] + ' inbox'})
            service.state['sessions'].append(session)
            sid = session['id']
        from .shared_conversation import is_shared
        if is_shared(session) or session.get('externalAgent', {}).get('id') != selected['id']:
            raise PermissionError('Outbox destination must be this assistant’s private direct conversation.')
        access = Access(sid, selected['id'], {'binding': binding})
        self.require(access, 'externalOutbox')
        if not saved:
            service.db.execute('INSERT INTO external_outbox_cursors VALUES (?,?,?,?)',
                               (binding, selected['id'], sid, 0))
            service._publish_changes(sessions={sid})
        return access, saved[1] if saved else 0

    async def request(self, http, config, path, *, payload=None):
        # Existing private reader rejects symlinks, oversized/nonprivate files.
        from .external_instance import _credential
        token_path = Path(config['tokenFile'])
        if token_path.stat().st_mode & 0o077:
            raise ValueError('Outbox token file must be private.')
        credential = _credential(config['tokenFile'])
        async with http.request('GET' if payload is None else 'POST', config['url'] + path,
                json=payload, headers={'Authorization': 'Bearer ' + credential},
                allow_redirects=False, timeout=ClientTimeout(total=10)) as response:
            if response.status != 200:
                raise ValueError('Outbox source temporarily unavailable.')
            body = bytearray()
            async for chunk in response.content.iter_chunked(16384):
                body.extend(chunk)
                # A valid 50-item Vigil page can contain 32k Unicode bodies,
                # escaped as surrogate pairs by JSON. Bound without truncating it.
                if len(body) > 32_000_000:
                    raise ValueError('Outbox response exceeds limit.')
            return json.loads(body)

    async def callbacks(self, http, config, access):
        service = self.service
        async with service.lock:
            self.require(access, 'externalOutbox')
            rows = service.db.execute('SELECT item_id,action,payload,question_id FROM external_outbox_callbacks '
                                      'WHERE binding=? LIMIT 50', (access.source['binding'],)).fetchall()
        for ident, action, payload, question_id in rows:
            # Revalidate immediately before sending; never follow source URLs.
            self.require(access, 'externalOutbox')
            try:
                result = await self.request(http, config, '/outbox/' + quote(ident, safe='') + '/' + action,
                                            payload=json.loads(payload))
            except (ClientError, OSError, ValueError, asyncio.TimeoutError):
                continue  # A callback never blocks new notices or another human answer.
            item = result.get('item') or {}
            confirmed = (item.get('state') == 'resolved' and item.get('resolution') == json.loads(payload)
                         if action == 'resolve' else
                         item.get('state') in {'acked', 'resolved'}
                         or item.get('state') == 'digested' and item.get('acked_at') is not None)
            if str(item.get('id')) != ident or not confirmed:
                continue  # Preserve the durable obligation, never call it delivered.
            async with service.lock:
                self.require(access, 'externalOutbox')
                removed = service.db.execute('DELETE FROM external_outbox_callbacks WHERE binding=? AND item_id=? '
                                   'AND action=? AND payload=?', (access.source['binding'], ident, action, payload))
                if not removed.rowcount:
                    continue  # A newer obligation superseded this in-flight one.
                if question_id:
                    record = service.questions.store.get(access.session_id, question_id)
                    record['delivery'].update(status='accepted', updatedAt=time.time())
                    service.questions.store.put(record)
                    service.questions.sync({access.session_id})
                for row in service._session(access.session_id).get('ownerOutbox', []):
                    if (row.get('outboxBridge') or {}).get('itemId') == int(ident):
                        row['status'] = 'resolved' if action == 'resolve' else 'acked'
                service._publish_changes(sessions={access.session_id})

    async def poll(self, http, agent_id):
        service = self.service
        async with service.lock:
            selected, config, binding = self.enrollment(agent_id)
            access, cursor = self.bind(selected, config, binding)
        # Deliver human answers even when the source's new-items page is full.
        await self.callbacks(http, config, access)
        page = await self.request(http, config, f'/outbox?after={cursor}&include_quiet=true&limit=50')
        if page.get('schema') != 1 or not isinstance(page.get('items'), list) or len(page['items']) > 50:
            raise ValueError('Invalid outbox page.')
        for item in page['items']:
            ident = item.get('id')
            if type(ident) is not int or not cursor < ident <= 2**63 - 1:
                raise ValueError('Invalid outbox cursor order.')
            items = [item]
            if item.get('is_digest') is True:
                entries = item.get('digest_items')
                if not isinstance(entries, list) or len(entries) > 20:
                    raise ValueError('Invalid outbox digest.')
                # Previews can be truncated; original decisions need their exact
                # body/options and resolve id, not the digest's synthetic id.
                items = []
                for entry in entries:
                    original_id = entry.get('id')
                    if type(original_id) is not int or not 0 < original_id < ident:
                        raise ValueError('Invalid digest original.')
                    original = await self.request(http, config, f'/outbox/{original_id}')
                    original = original.get('item') or {}
                    if original.get('id') != original_id:
                        raise ValueError('Digest original unavailable.')
                    if original.get('state') != 'resolved':
                        items.append({**original, 'notify': item.get('notify', True)})
            for original in items:
                oid = original['id']
                options = original.get('options', [])
                if (not isinstance(options, list) or len(options) > 12
                        or any(not isinstance(option, str) or not option.strip() or len(option) > 1000 for option in options)
                        or original.get('kind') == 'decision' and len({option.strip() for option in options}) < 2):
                    raise ValueError('Invalid outbox options.')
                await ingest(self, access, {
                    'requestId': f'vigil:{agent_id}:{oid}', 'sourceOutboxId': oid,
                    'kind': original['kind'], 'title': original['title'],
                    'content': original['body'] or '(No additional details.)',
                    'options': [{'id': str(i), 'label': option} for i, option in enumerate(options)],
                    'notify': original.get('notify', True), 'untrusted': original.get('untrusted', False)},
                    bridge={'binding': binding, 'agentId': agent_id, 'itemId': oid, 'sessionId': access.session_id})
            async with service.lock:
                self.require(access, 'externalOutbox')
                if item.get('is_digest') is True:
                    # This synthetic envelope has no standalone decision or card.
                    # Its complete originals are now durably retained; receipt the
                    # envelope so Vigil can eventually prune the delivered bundle.
                    queue_callback(service, {'binding': binding, 'agentId': agent_id,
                        'itemId': ident, 'sessionId': access.session_id}, 'ack')
                service.db.execute('UPDATE external_outbox_cursors SET cursor=? WHERE binding=?', (ident, binding))
                service.db.commit()
            cursor = ident

    async def tick(self, http):
        """Bounded per-source retries; one broken assistant never kills the loop."""
        async with self.lock:
            agents = (getattr(self.service, 'server_config', None) or {}).get('externalAgents', [])
            for row in agents:
                if (not isinstance(row, dict) or not isinstance(row.get('outbox'), dict)
                        or not row['outbox'].get('enabled') or not isinstance(row.get('id'), str)):
                    continue
                ident = row['id']
                if self.due.get(ident, 0) > time.monotonic():
                    continue
                try:
                    async with asyncio.timeout(30):
                        await self.poll(http, ident)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    # Do not save exception messages: transports may echo credentials.
                    count = min(8, self.failures.get(ident, 0) + 1)
                    self.failures[ident] = count
                    self.due[ident] = time.monotonic() + min(300, 2**count)
                else:
                    self.failures.pop(ident, None)
                    self.due[ident] = time.monotonic() + row['outbox'].get('pollIntervalSeconds', 15)

    async def run(self):
        async with ClientSession() as http:
            while not self.service.closed:
                await self.tick(http)
                await asyncio.sleep(1)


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