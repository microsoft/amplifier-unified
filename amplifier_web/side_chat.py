"""Side chat: one hidden, tool-free conversation beside a main chat.

This module owns the reserved ``side-chat`` purpose: the only place that creates
such a record, the shared refusal for generic actions and data routes, the
frozen copy of the main chat and the five ``sideChat.*`` actions. The worker
side of the tool-free policy lives in ``side_chat_profile``.

``sessionId`` in every ``sideChat.*`` action is the *main* chat.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
from contextvars import ContextVar
from datetime import datetime, UTC
import hashlib
import json
import logging
from pathlib import Path
import shutil
import time
import uuid

from .action_schema import schema, string
from .errors import AppError
from .side_chat_capture import BUSY, LIMIT, capture, main_edited

LOG = logging.getLogger(__name__)
PURPOSE = 'side-chat'
# Directory SQL: generic listings, counts and reads never include a side chat.
NOT_SIDE_SQL = "IFNULL(purpose,'')!='side-chat'"
TITLE = 'Side chat'
POLICY = 'tool-free'
QUESTION_LIMIT = 32000
SETTLE_SECONDS = 30

# Host-only. Callers cannot supply or forge it: it is set around the few internal
# dispatches this module performs against its own side sessions, and is bound to
# that asyncio task so worker readers started meanwhile never inherit it.
_GRANT: ContextVar[tuple] = ContextVar('side_chat_grant', default=(None, frozenset()))


def granted_ids():
    task, identities = _GRANT.get()
    return identities if task is not None and task is asyncio.current_task() else frozenset()


def is_side(row):
    return bool(row) and row.get('sessionPurpose') == PURPOSE


def verified(row):
    """A reserved-purpose row is usable only with its matching host record."""
    link = (row or {}).get('sideChat')
    return bool(is_side(row) and row.get('sessionKind') == 'internal' and not row.get('parentId')
                and isinstance(link, dict) and link.get('version') == 1
                and isinstance(link.get('sourceSessionId'), str) and link['sourceSessionId'])


def summary_link(value):
    """The bounded link carried by directory and browser summaries."""
    if not isinstance(value, dict):
        return value
    return {key: value[key] for key in ('version', 'sourceSessionId') if key in value}


def public_link(value):
    """Browser detail: the link and capture facts, never host file paths."""
    if not isinstance(value, dict):
        return value
    return {**summary_link(value), **({'capture': value['capture']} if 'capture' in value else {})}


def redact(state):
    """Omit side rows from an agent-facing snapshot."""
    rows = state.get('sessions', [])
    hidden = {row['id'] for row in rows if is_side(row)}
    if not hidden:
        return state
    return {**state, 'sessions': [row for row in rows if not is_side(row)],
            'runtimeControl': {key: value for key, value in state.get('runtimeControl', {}).items()
                               if key not in hidden}}


class SideChats:
    """Main-chat to side-chat links. Loaded once; kept current by this module."""

    def __init__(self, service):
        self.service = service
        self.links = {}
        self.identities = set()
        self.locks = {}
        self.loaded = False

    def _add(self, row):
        self.identities.update(value for value in (row.get('id'), row.get('runtimeSessionId'),
                                                  row.get('nativeIdentity')) if value)
        link = row.get('sideChat') or {}
        if link.get('sourceSessionId'):
            self.links[link['sourceSessionId']] = row['id']

    def load(self):
        if self.loaded:
            return
        directory = getattr(self.service, 'directory', None)
        if directory is not None:
            for row in directory.select('purpose=?', (PURPOSE,), limit=-1, state=self.service.state):
                self._add(row)
        for row in self.service.state.get('sessions', []):
            if is_side(row):
                self._add(row)
        self.loaded = True

    def peek(self, main_id):
        """The recorded side session ID. Safe during publication: admits nothing."""
        self.load()
        return self.links.get(main_id)

    def link(self, main_id):
        """The usable (verified, admitted) side session ID for a main chat."""
        identity = self.peek(main_id)
        return identity if identity is not None and self.row(identity) is not None else None

    def row(self, identity):
        row = next((item for item in self.service.state.get('sessions', []) if item['id'] == identity), None)
        if row is None:
            directory = getattr(self.service, 'directory', None)
            metadata = directory.resolve(identity) if directory is not None else None
            if metadata is not None and is_side(metadata):
                row = self.service._admit_session(metadata)
        return row if verified(row) else None

    def remember(self, row):
        self.load()
        self._add(row)

    def forget(self, identity):
        self.links = {main: side for main, side in self.links.items() if side != identity}
        self.identities.discard(identity)

    def contains(self, identity):
        """Is this public, native or runtime ID a side chat?"""
        if not isinstance(identity, str) or not identity:
            return False
        self.load()
        return identity in self.identities


# Client interest: which sessions a client needs beyond the ones it already shows.

def open_side_chat(record, link):
    canvas = (record or {}).get('canvas') or {}
    main = canvas.get('sessionId')
    if canvas.get('kind') != PURPOSE or not canvas.get('open') or not main or main != record.get('selectedSessionId'):
        return None
    return link(main)


def interests(service, record, *, voice=False, subagent=False):
    """The one client-interest rule: selected chat, plus voice/subagent where a
    caller already used them, plus the side chat whose tab is open."""
    record = record or {}
    ids = {record.get('selectedSessionId')}
    if voice:
        ids.add(service._state.get('voice', {}).get('sessionId'))
    if subagent:
        ids.add((record.get('view', {}).get('subagentHistory') or {}).get('sessionId'))
    links = getattr(service, 'side_chats', None)
    if links is not None:
        ids.add(open_side_chat(record, links.peek))
    ids.discard(None)
    return ids


# One authorization rule and one default refusal.

def refuse(message='Side chat content is private to its main chat. Use the sideChat actions.'):
    return AppError(message, 403, code='side_chat_scope')


def authorize(service, main_id, origin, caller):
    """The person in the UI, or the root agent of exactly this main chat."""
    from .collaboration import PRINCIPAL
    from .participant_capabilities import capabilities_for
    from .session_navigation import is_top_level
    if not main_id:
        raise refuse('Choose the main chat.')
    if service.side_chats.contains(main_id):
        raise refuse('A side chat cannot have its own side chat.')
    main = service._session(main_id)
    if origin not in {'ui', 'user'}:
        own = {main['id'], main.get('runtimeSessionId'), main.get('nativeIdentity')}
        if caller != main['id'] or PRINCIPAL.get() not in own | {None}:
            raise refuse('Only the person or this chat\u2019s root agent can use its side chat.')
    elif caller and caller != main['id']:
        raise refuse('Only the person or this chat\u2019s root agent can use its side chat.')
    if (main.get('sessionKind', 'root') != 'root' or not is_top_level(main) or main.get('externalAgent')
            or not capabilities_for(main).native_runtime):
        raise refuse('Side chat is not available for this kind of chat.')
    return main


def _session_arguments(args, by_id):
    """Every session-identity value in an action's arguments."""
    def visit(value, depth):
        if depth > 4:
            return
        if isinstance(value, dict):
            for key, item in value.items():
                lowered = str(key).lower()
                if lowered.endswith('sessionid') or lowered.endswith('session_id'):
                    yield item
                elif lowered.endswith('sessionids'):
                    yield from (item if isinstance(item, list) else [item])
                else:
                    yield from visit(item, depth + 1)
        elif isinstance(value, list):
            for item in value[:200]:
                yield from visit(item, depth + 1)
    yield from visit(args, 0)
    if by_id:
        yield args.get('id')


def guard(service, action, args, caller, *, target=None):
    """Refuse every generic action against a side chat unless this module set the
    host-only grant. New actions are refused automatically."""
    links = getattr(service, 'side_chats', None)
    if links is None:
        return
    if action == 'session.create' and args.get('purpose') == PURPOSE:
        raise refuse('Only sideChat.ask can create a side chat.')
    granted = granted_ids()
    if caller and caller not in granted and links.contains(caller):
        raise refuse('A side chat has no actions.')
    if action.startswith('sideChat.'):
        return  # Its own authorization names the main chat.
    if is_side(target) and target['id'] not in granted:
        raise refuse()
    for value in _session_arguments(args, True):
        if isinstance(value, str) and value not in granted and links.contains(value):
            raise refuse()


def refuse_identity(service, identity):
    """Data routes that bypass dispatch call the same check."""
    links = getattr(service, 'side_chats', None)
    if links is not None and identity not in granted_ids() and links.contains(identity):
        raise refuse()


def http_guard(service):
    """Default refusal for HTTP data routes that name a session."""
    from aiohttp import web

    @web.middleware
    async def middleware(request, handler):
        values = [request.match_info.get(key) for key in ('session_id', 'sessionId', 'identity', 'id')]
        values += [request.query.get(key) for key in ('sessionId', 'session_id', 'id')]
        # Only route families that parse with request.json(), which keeps the
        # body; other routes stream it and must receive it untouched.
        if (request.method == 'POST' and request.content_type == 'application/json'
                and request.path.startswith(('/api/conversation/', '/api/voice/'))
                and 0 < (request.content_length or 0) <= 262144):
            try:
                body = await request.json()
            except ValueError:
                body = None  # The route reports its own malformed-body error.
            if isinstance(body, dict):
                values += list(_session_arguments(body, False))
        try:
            for value in values:
                if value:
                    refuse_identity(service, value)
        except AppError as exc:
            return web.json_response({'error': str(exc), 'code': exc.code}, status=exc.status)
        return await handler(request)
    return middleware


# Model and question.

def frozen_selection(service, main):
    """The main chat's effective provider, model and effort. Never a fallback."""
    from .new_chat import inherited_candidate, normalize_inherited_selection
    candidates = (main.get('selection'), (main.get('runtimeReport') or {}).get('effective_selection'),
                  main.get('inheritedSelection'), inherited_candidate(service.data_dir, main),
                  main.get('initialModel'))
    for value in candidates:
        chosen = normalize_inherited_selection(value)
        if chosen and chosen.get('model'):
            return chosen
    raise AppError('This chat has no confirmed model yet. Send a message in the main chat or choose a model, '
                   'then ask on the side.', 409, code='model_unavailable')


def quoted_question(main, text, quote):
    """Add the exact selected passage to the question, after checking its source."""
    if not quote:
        return text
    from .message_interactions import _selection_spans, message
    row = message(main, quote['messageId'])
    source = row.get('text', '')
    digest = hashlib.sha256(source.encode()).hexdigest()
    spans = _selection_spans({'sourceDigest': quote['sourceDigest'], 'spans': quote['spans']}, digest, len(source))
    excerpt = ''.join(source[span['start']:span['end']] for span in spans)
    if len(excerpt) > LIMIT:
        raise AppError('Choose a passage of at most 12,000 characters. Nothing was shortened.')
    speaker = 'me' if row['role'] == 'user' else 'Amplifier'
    return f'Passage from the main chat, by {speaker}:\n' + _quoted(excerpt) + '\n\n' + text


def _quoted(text):
    return '\n'.join('> ' + line for line in text.split('\n'))


# Actions.

def definitions():
    sid = {'sessionId': string(200)}
    interval = schema({'start': {'type': 'integer', 'minimum': 0}, 'end': {'type': 'integer', 'minimum': 1}},
                      ['start', 'end'])
    spans = {'type': 'array', 'minItems': 1, 'maxItems': 128, 'items': interval}
    quote = schema({'messageId': string(200), 'sourceDigest': string(64), 'spans': spans},
                   ['messageId', 'sourceDigest', 'spans'])
    selection = {'oneOf': [
        schema({'sourceDigest': string(64), 'start': {'type': 'integer', 'minimum': 0},
                'end': {'type': 'integer', 'minimum': 1}}, ['sourceDigest', 'start', 'end']),
        schema({'sourceDigest': string(64), 'spans': spans}, ['sourceDigest', 'spans'])]}
    return {
        'sideChat.ask': (
            'Ask a question beside a main chat, only when the user asks. sessionId is the MAIN chat. The first '
            'question freezes a text copy of that chat and starts one hidden, tool-free side chat; later '
            'questions continue it. It never sends to, changes or stops the main chat. One question at a time. '
            'quote adds an exact passage of a main message to the question. replace:true (person only, after '
            'confirmation) permanently deletes the current side chat first and takes a new copy.',
            schema({**sid, 'text': {**string(QUESTION_LIMIT), 'minLength': 1}, 'quote': quote,
                    'replace': {'type': 'boolean'}}, ['sessionId', 'text'])),
        'sideChat.read': (
            'Read the side chat of main chat sessionId: status, capture facts, usage and a bounded page of '
            'messages. Reading brings side text into your context. clientId of a connected client showing the '
            'main chat also returns expectedDraftRevision (a counter, never draft text). partial marks an '
            'interrupted answer, which cannot be added to a draft.',
            schema({**sid, 'offset': {'type': 'integer', 'minimum': 0},
                    'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100}, 'clientId': string(200)},
                   ['sessionId'])),
        'sideChat.stop': ('Stop only the side answer of main chat sessionId.', schema(sid)),
        'sideChat.discard': (
            'Permanently delete the side chat of main chat sessionId. Call without confirmationToken to preview, '
            'then with the returned token to stop any side answer and delete its history. The main chat and all '
            'files remain.', schema({**sid, 'confirmationToken': string(100)}, ['sessionId'])),
        'sideChat.addToDraft': (
            'Append one completed side answer, or a selection of it, to the main chat draft in one client as '
            '"From a side chat:" with a Markdown quote. Never sends. Supply exactly one precondition: '
            'expectedDraft (interactive UI) or expectedDraftRevision from sideChat.read (agents). At most 12,000 '
            'characters; nothing is shortened. Never returns draft text.',
            schema({**sid, 'messageId': string(200), 'clientId': string(200), 'expectedDraft': {'type': 'string'},
                    'expectedDraftRevision': {'type': 'integer', 'minimum': 1}, 'selection': selection},
                   ['sessionId', 'messageId', 'clientId'])),
    }


def draft_revision(record, session_id):
    """One client's monotonic draft counter, without exposing its text."""
    return record.get('draftRevisions', {}).get(session_id or '', 1)


def _partial(row):
    return bool(row.get('partial') or row.get('source') == 'interrupted-stream')


def _incomplete(row):
    """An assistant row that never became a finished answer."""
    return _partial(row) or bool(row.get('ephemeral') or row.get('thinking') or row.get('streaming')
                                 or (row.get('metadata') or {}).get('ephemeral'))


def _receipt(service, command_id, fingerprint):
    previous = service.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (command_id,)).fetchone()
    if not previous:
        return None
    if previous[0] != fingerprint:
        raise AppError('This command ID was already used with different contents.', 409)
    return {**json.loads(previous[1]), 'duplicate': True}


def _save_receipt(service, command_id, fingerprint, result):
    receipt = {'accepted': True, 'revision': service.state['revision'], 'effects': [], 'result': result}
    service.db.execute('INSERT OR IGNORE INTO commands VALUES (?,?,?)', (command_id, fingerprint, json.dumps(receipt)))
    service.db.commit()
    return receipt


def _busy(row):
    return row.get('status') in BUSY or any(
        item.get('role') == 'user' and (item.get('delivery') or {}).get('status') == 'sending'
        for item in row.get('messages', [])[-1:])


def _existing(service, main_id):
    identity = service.side_chats.link(main_id)
    if identity is None:
        return None
    return service._session(identity, hydrate=True)


def _require(service, main_id):
    row = _existing(service, main_id)
    if row is None or not any(item.get('role') == 'user' for item in row.get('messages', [])):
        raise AppError('This chat has no side chat.', 404, code='side_chat_missing')
    return row


@contextlib.contextmanager
def _granted(identity):
    token = _GRANT.set((asyncio.current_task(), granted_ids() | {identity}))
    try:
        yield
    finally:
        _GRANT.reset(token)


async def _create(service, main, args, command_id):
    """Copy the main chat and record one hidden side chat."""
    from .host.config import write_private
    from .host.storage import SessionStore
    from .managed_deletion import remove_orphan_metadata_lock
    async with service.lock:
        main = service._session(main['id'], hydrate=True)
        selection = frozen_selection(service, main)
        workspace = main.get('workspace')
        bundle = main.get('bundle')
        native_source = main.get('runtimeSessionId') or main.get('nativeIdentity') or main['id']
    if not workspace or not Path(workspace).is_dir():
        raise AppError('Restore this chat\u2019s folder before asking on the side.', 409)
    text, facts, source = await capture(service, main['id'], selection)
    identity = str(uuid.uuid4())
    reference = service.data_dir / 'sessions' / identity / 'side-chat-reference.md'
    now = time.time()
    link = {'version': 1, 'sourceSessionId': main['id'], 'policy': POLICY, 'capture': facts,
            'source': source, 'referencePath': str(reference.absolute())}

    def persist_native():
        write_private(reference, text, owned_root=service.data_dir)
        # Native metadata keeps a rescan from ever listing this as a chat.
        SessionStore.for_app(service.data_dir, workspace).save(identity, [], {
            'session_id': identity, 'parent_id': None, 'working_dir': workspace, 'name': TITLE,
            'session_visibility': 'internal', 'session_purpose': PURPOSE, 'side_chat_source': native_source,
            'application_host': 'Amplifier Web', 'created': datetime.now(UTC).isoformat()})

    writer = record = None
    try:
        writer = asyncio.ensure_future(asyncio.to_thread(persist_native))
        await asyncio.shield(writer)
        async with service.lock:
            service._session(main['id'], hydrate=False)  # Not deleted meanwhile.
            record = service.cold_display.record({
                'id': identity, 'title': TITLE, 'titleSource': 'manual', 'autoName': False, 'bundle': bundle,
                'workspace': workspace, 'status': 'idle', 'createdAt': now, 'recentActivityAt': now,
                'messages': [], 'workers': [], 'approvals': [], 'historyManaged': False,
                '_collaborationHostInstanceId': service.instance_id, 'sessionKind': 'internal',
                'sessionPurpose': PURPOSE, 'parentId': None, 'selection': selection, 'interruptionRevision': 0,
                **({'workspaceId': main['workspaceId']} if main.get('workspaceId') else {}), 'sideChat': link})
            service.state['sessions'].insert(0, record)
            service.side_chats.remember(record)
            service._publish_changes(sessions={identity})
    except BaseException:
        if writer is not None:
            await asyncio.wait({writer})  # Never remove files under a running writer.
        native = SessionStore.for_app(service.data_dir, workspace).directory(identity)
        _remove_unpublished(service, identity, record, reference.parent, native)
        remove_orphan_metadata_lock(native)
        raise
    return record


def _remove_unpublished(service, identity, record, *folders):
    """A side chat that failed during creation leaves no record and no files."""
    if record is not None:
        try:
            service.state['sessions'] = [row for row in service.state['sessions'] if row['id'] != identity]
            service.side_chats.forget(identity)
            service._publish_changes(sessions={identity})
        except Exception:
            LOG.warning('Could not publish removal of an unfinished side chat', exc_info=True)
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)


async def _start(service, identity):
    """Start or confirm the tool-free worker before a question is accepted."""
    start = getattr(service.runtime, 'start', None)
    if not callable(start):
        # Without a confirmed tool-free worker nothing may be sent.
        from .side_chat_profile import ReadOnlyUnavailable
        raise AppError(str(ReadOnlyUnavailable()) + ' Your question was kept.', 409, code=ReadOnlyUnavailable.code)
    async with service.lock:
        row = service._session(identity, hydrate=True)
        snapshot = service.adapter_for(row).dispatch_snapshot(row)
    try:
        await start(snapshot, service.on_runtime_event)
    except Exception as exc:
        code = getattr(exc, 'code', None) or 'side_chat_start_failed'
        raise AppError(str(exc) + ' Your question was kept.', 409, code=code) from exc


async def _stop_worker(service, identity):
    """End the side worker so its shutdown writes happen before any deletion stamp."""
    warmup = service.warmup.pending.get(identity)
    if warmup:
        warmup.cancel()
        await asyncio.gather(warmup, return_exceptions=True)
    if service.runtime:
        try:
            await service.runtime.stop(identity)
        except Exception as exc:
            raise AppError('The side chat did not stop. Nothing was deleted.', 409,
                           code='side_chat_busy') from exc


async def _delete(service, identity):
    """History-only deletion through the maintained deletion owner.

    Returns only once the side history is confirmed removed.
    """
    from .managed_deletion import dispatch, remove_orphan_metadata_lock
    from .session_files import sessions_dir
    await _stop_worker(service, identity)
    workspace = service._session(identity, hydrate=False).get('workspace')
    preview = await dispatch(service, 'session.deletePreview', {'id': identity}, 'user', False)
    result = (await dispatch(service, 'session.delete', {'id': identity,
        'confirmationToken': preview['result']['confirmationToken']}, 'user', False))['result']
    purge = (getattr(service, 'deletion_purge_tasks', None) or {}).get(identity)
    if purge is not None:
        await asyncio.wait({purge})  # Never cancels the purge.
    saved = service.db.execute('SELECT phase FROM managed_deletions WHERE id=?', (identity,)).fetchone()
    if result.get('cleanupPending') or not saved or saved[0] != 'done':
        raise AppError('The side chat was removed, but its saved history is not fully deleted yet. '
                       'File cleanup is still pending.', 409, code='side_chat_cleanup_pending')
    if workspace:
        remove_orphan_metadata_lock(sessions_dir(workspace) / identity)
    service.side_chats.forget(identity)


async def stop(service, identity, command_id=None):
    """Stop the current side answer only; a newer question is not interrupted."""
    from .message_delivery import execution_boundary
    async with service.lock:
        row = service._session(identity, hydrate=False)
        if not _busy(row):
            return False
        boundary = execution_boundary(row)
    # The host performs this for an already authorized caller; side sessions are
    # never a caller's own target, so peer rules do not apply to them.
    with _granted(identity):
        await service.dispatch('conversation.stop', {'sessionId': identity, 'expectedExecution': boundary},
                               'user', command_id, include_state=False)
    return True


async def settle(service, identity):
    """Stop and wait. Returns False when the answer could not be confirmed stopped."""
    await stop(service, identity)
    deadline = time.monotonic() + SETTLE_SECONDS
    while True:
        async with service.lock:
            if not _busy(service._session(identity, hydrate=False)):
                return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(0.05)


async def ask(service, main, args, command_id):
    command_id = command_id or str(uuid.uuid4())
    fingerprint = hashlib.sha256(json.dumps(['sideChat.ask', args, main['id']], sort_keys=True).encode()).hexdigest()
    input_id = str(uuid.uuid5(uuid.NAMESPACE_URL, 'side-chat:' + command_id))
    async with service.side_chats.locks.setdefault(main['id'], asyncio.Lock()):
        replay = _receipt(service, command_id, fingerprint)
        if replay:
            return replay
        if not args['text'].strip():
            raise AppError('Enter a question.')
        question = quoted_question(service._session(main['id'], hydrate=True), args['text'], args.get('quote'))
        row = _existing(service, main['id'])
        if row is not None and not any(item.get('role') == 'user' for item in row.get('messages', [])):
            # A crash before the first question was accepted left a reservation.
            await _delete(service, row['id'])
            row = None
        if (row is not None and args.get('replace')
                and not any(item.get('inputId') == input_id for item in row.get('messages', []))):
            # The person confirmed a new side chat: history only, after its answer stops.
            if not await settle(service, row['id']):
                raise AppError('The side answer did not stop. Nothing was replaced.', 409, code='side_chat_busy')
            await _delete(service, row['id'])
            row = None
        created = row is None
        sent = None if created else next((item for item in row['messages'] if item.get('inputId') == input_id), None)
        if sent is None:
            if row is not None and _busy(row):
                raise AppError('The side chat is still answering. Wait or stop it, then ask again.',
                               409, code='side_chat_busy')
            if created:
                row = await _create(service, main, args, command_id)
            identity = row['id']
            try:
                await _start(service, identity)
                with _granted(identity):
                    await service.dispatch('conversation.send',
                        {'sessionId': identity, 'text': question, 'preserveDraft': True},
                        'user', input_id, include_state=False)
            except BaseException:
                async with service.lock:
                    accepted = any(item.get('inputId') == input_id
                                   for item in service._session(identity, hydrate=True).get('messages', []))
                if created and not accepted:
                    try:
                        await _delete(service, identity)
                    except Exception:  # Keep the original failure; the next question retries cleanup.
                        LOG.warning('Could not delete an unused side chat', exc_info=True)
                raise
        async with service.lock:
            row = service._session(row['id'], hydrate=True)
            sent = next((item for item in row['messages'] if item.get('inputId') == input_id), {})
            return _save_receipt(service, command_id, fingerprint, {
                'sessionId': main['id'], 'created': created, 'inputId': input_id,
                'delivery': (sent.get('delivery') or {}).get('status', 'unknown'),
                'capture': copy.deepcopy(row['sideChat']['capture'])})


def read(service, main, args, origin):
    row = _require(service, main['id'])
    answering = _busy(row)
    visible = [item for item in row.get('messages', [])
               if item.get('role') in {'user', 'assistant'} and not item.get('ephemeral') and not item.get('thinking')]
    turn = next((index for index in range(len(visible) - 1, -1, -1) if visible[index]['role'] == 'user'), 0)
    offset, limit = args.get('offset', 0), args.get('limit', 50)
    page = [{'id': item['id'], 'role': item['role'], 'text': item.get('text', ''),
             'createdAt': item.get('createdAt'),
             'complete': item['role'] != 'assistant' or not (_incomplete(item) or answering and index > turn),
             'partial': item['role'] == 'assistant' and _partial(item),
             **({'inputId': item['inputId']} if item.get('inputId') else {}),
             **({'delivery': item['delivery'].get('status')} if item.get('delivery') else {})}
            for index, item in enumerate(visible)][offset:offset + limit]
    status = row.get('status', 'idle')
    if not answering and status not in {'error', 'stopped'} and visible and visible[-1]['role'] == 'user':
        status = 'interrupted'
    from .capacity import usage_snapshot
    try:
        usage = usage_snapshot(row)
        usage = {'calls': len(usage.get('receipts', [])), 'metrics': usage.get('metrics', {})}
    except (KeyError, TypeError, ValueError):
        usage = None
    streaming = row.get('streaming')
    result = {'sessionId': main['id'], 'status': status, 'answering': answering,
              'preparing': (row.get('preparation') or {}).get('status') == 'preparing',
              'capture': copy.deepcopy(row['sideChat']['capture']), 'mainEdited': main_edited(service, row),
              'model': copy.deepcopy(row.get('selection')), 'usage': usage, 'messages': page,
              'offset': offset, 'total': len(visible),
              'nextOffset': offset + len(page) if offset + len(page) < len(visible) else None,
              'streaming': streaming.get('text') if isinstance(streaming, dict) else streaming,
              'error': row.get('error')}
    if args.get('clientId'):
        target = _client(service, main['id'], args['clientId'], origin)
        with service.clients.bind(target):
            result['expectedDraftRevision'] = draft_revision(service.clients.record(), main['id'])
    return result


def _client(service, main_id, client_id, origin):
    from .agent_canvas import target
    return target(service, main_id, client_id, required=True, connected_only=origin not in {'ui', 'user'})[0]


def add_to_draft(service, main, args, origin):
    row = _require(service, main['id'])
    messages = row.get('messages', [])
    index = next((index for index, item in enumerate(messages) if item.get('id') == args['messageId']), None)
    if index is None or messages[index].get('role') != 'assistant':
        raise AppError('Choose a completed side chat answer.', 404, code='side_chat_missing')
    answer = messages[index]
    if _busy(row) and not any(item.get('role') == 'user' for item in messages[index + 1:]):
        raise AppError('Wait for the side answer to finish.', 409, code='side_chat_busy')
    if _incomplete(answer):
        raise AppError('This answer is incomplete. Choose a completed side chat answer.', 409,
                       code='side_chat_incomplete')
    text = answer.get('text', '')
    if 'selection' in args:
        from .message_interactions import _selection_spans
        spans = _selection_spans(args['selection'], hashlib.sha256(text.encode()).hexdigest(), len(text))
        text = ''.join(text[span['start']:span['end']] for span in spans)
    if not text.strip():
        raise AppError('This answer has no text to add.')
    if len(text) > LIMIT:
        raise AppError('Choose a passage of at most 12,000 characters. Nothing was shortened.')
    if ('expectedDraft' in args) == ('expectedDraftRevision' in args):
        raise AppError('Supply exactly one of expectedDraft or expectedDraftRevision.')
    if 'expectedDraft' in args and origin not in {'ui', 'user'}:
        # A text precondition would let a caller test guesses about a private draft.
        raise refuse('Agents use expectedDraftRevision from sideChat.read.')
    if 'expectedDraftRevision' in args and origin in {'ui', 'user'}:
        raise AppError('The app supplies expectedDraft, not expectedDraftRevision.')
    if origin in {'ui', 'user'} and service.clients.current.get() not in {None, args['clientId']}:
        raise refuse('Add to the draft of this client.')
    target = _client(service, main['id'], args['clientId'], origin)
    with service.clients.bind(target):
        record = service.clients.record()
        if record is None or record.get('selectedSessionId') != main['id']:
            raise AppError('Choose a client displaying the main chat.', 409, code='ui_client_required')
        draft = record.get('drafts', {}).get(main['id'], '')
        revision = draft_revision(record, main['id'])
        if (draft != args['expectedDraft'] if 'expectedDraft' in args else revision != args['expectedDraftRevision']):
            raise AppError('The draft changed. Nothing was added; try again.', 409, code='draft_changed')
        separator = '' if not draft or draft.endswith('\n\n') else '\n' if draft.endswith('\n') else '\n\n'
        service.clients.draft(main['id'], draft + separator + 'From a side chat:\n\n' + _quoted(text) + '\n\n')
        revision = draft_revision(record, main['id'])
        service._publish_changes(sessions={main['id']}, globals={'view'})
    return {'sessionId': main['id'], 'messageId': answer['id'], 'clientId': target, 'added': True,
            'sent': False, 'draftRevision': revision}


async def discard(service, main, args, origin):
    row = _existing(service, main['id'])
    if row is None:
        raise AppError('This chat has no side chat.', 404, code='side_chat_missing')
    identity = row['id']
    from .managed_deletion import dispatch as deletion
    async with service.side_chats.locks.setdefault(main['id'], asyncio.Lock()):
        if not args.get('confirmationToken'):
            preview = (await deletion(service, 'session.deletePreview', {'id': identity}, origin, False))['result']
            async with service.lock:
                current = service._session(identity, hydrate=True)
                return {'sessionId': main['id'], 'preview': True, 'answering': _busy(current),
                        'messages': len(current.get('messages', [])), 'confirmationToken': preview['confirmationToken'],
                        'expiresAt': preview['expiresAt'],
                        'description': 'Permanently delete this side chat and its history. The main chat and all '
                                       'files remain.' + (' Its answer will stop.' if _busy(current) else '')}
        saved = service.db.execute('SELECT token,value FROM managed_deletions WHERE id=?', (identity,)).fetchone()
        if (not saved or saved[0] != args['confirmationToken']
                or json.loads(saved[1]).get('expiresAt', 0) < time.time()):
            raise AppError('Preview the side chat deletion again before confirming.', 409)
        if not await settle(service, identity):
            raise AppError('The side answer did not stop. Nothing was deleted.', 409, code='side_chat_busy')
        # Stopping changed the side history; the confirmed scope is unchanged.
        await _delete(service, identity)
    return {'sessionId': main['id'], 'discarded': True}


async def dispatch(service, action, args, origin, command_id, caller, *, include_state=True):
    async with service.lock:
        main = authorize(service, args['sessionId'], origin, caller)
    args = {**args, 'sessionId': main['id']}
    if action == 'sideChat.read':
        async with service.lock:
            return {'accepted': True, 'effects': [], 'result': read(service, main, args, origin)}
    if action == 'sideChat.ask':
        if args.get('replace') and origin not in {'ui', 'user'}:
            raise refuse('Agents replace a side chat with sideChat.discard and its confirmation, then ask.')
        receipt = await ask(service, main, args, command_id)
    else:
        command_id = command_id or str(uuid.uuid4())
        fingerprint = hashlib.sha256(json.dumps([action, args], sort_keys=True).encode()).hexdigest()
        receipt = _receipt(service, command_id, fingerprint)
        if receipt is None:
            if action == 'sideChat.stop':
                async with service.lock:
                    identity = _require(service, main['id'])['id']
                stopped = await stop(service, identity)
                result = {'sessionId': main['id'], 'stopped': stopped}
            elif action == 'sideChat.discard':
                result = await discard(service, main, args, origin)
            else:
                async with service.lock:
                    replay = _receipt(service, command_id, fingerprint)
                    if replay is None:
                        result = add_to_draft(service, main, args, origin)
                        replay = _save_receipt(service, command_id, fingerprint, result)
                receipt = replay
            if receipt is None:
                async with service.lock:
                    # A preview is not a command outcome; its token can be reissued.
                    receipt = ({'accepted': True, 'effects': [], 'result': result} if result.get('preview')
                               else _save_receipt(service, command_id, fingerprint, result))
    return {**receipt, **({'state': service.browser_state()} if include_state else {})}
