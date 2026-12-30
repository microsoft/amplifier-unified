"""Simple suggested-message generation backed by Chat helpers and a single cache table."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
import time
import uuid

from .chat_helpers import (
    DEFAULT_DRAFT_ASSIST_PROMPT,
    DEFAULT_HELPER_MAX_OUTPUT_TOKENS,
    DEFAULT_SUGGESTION_PROMPT,
    DRAFT_ASSIST_OUTPUT_CONTRACT,
    DRAFT_HELPER_MAX_OUTPUT_TOKENS,
    MAX_DECLINED_ITEM_CHARS,
    MAX_DECLINED_ITEMS,
    MAX_DRAFT_CHARS,
    SUGGESTION_OUTPUT_CONTRACT,
    build_draft_assist_prompt,
    build_suggestion_prompt,
    complete_helper,
    digest,
    extract_recent_conversation,
    parse_suggestion_response,
    read_settings,
    resolve_helper_model,
)
from .errors import AppError
from .helper_worker import HelperWorkerPool
from .session_navigation import is_top_level

# Set by the authenticated HTTP adapter for signed-in browser checks.
BROWSER = ContextVar('suggestion_browser', default=None)

_DRAFT_RECORD_LIMIT = 64
_DRAFT_RECORD_TTL_SECONDS = 300.0
_DRAFT_TIMEOUT_SECONDS = 60
_GHOST_TIMEOUT_SECONDS = 30

_LEGACY_TRIGGERS = (
    'suggestion_success_session_delete',
    'suggestion_success_session_change',
    'suggestion_success_session_change_v2',
)
_LEGACY_TABLES = (
    'suggestion_requests',
    'suggestion_cache_policy',
    'suggestion_fresh_completion',
    'suggestion_success_cache',
)


def definitions(schema, string):
    return {
        'session.suggestion.request': (
            'Request a suggested next message or explicit draft assistance using Chat helpers.',
            schema(
                {
                    'sessionId': string(200),
                    'requestId': string(100),
                    'expectedLastMessageId': string(200),
                    'manual': {'type': 'boolean'},
                    'draft': string(MAX_DRAFT_CHARS),
                    'declined': {
                        'type': 'array',
                        'maxItems': MAX_DECLINED_ITEMS,
                        'items': string(MAX_DECLINED_ITEM_CHARS),
                    },
                },
                [],
            ),
        ),
        'session.suggestion.status': (
            'Read the current suggested-message status for a conversation or explicit draft request.',
            schema({'sessionId': string(200), 'requestId': string(100)}, []),
        ),
        'session.suggestion.cancel': (
            'Cancel any in-flight suggested-message or draft-assistance request.',
            schema({'sessionId': string(200), 'requestId': string(100)}, []),
        ),
    }


def _wire(record):
    return {
        'sessionId': record.get('sessionId'),
        'requestId': record.get('requestId'),
        'status': record.get('status'),
        'suggestion': record.get('suggestion'),
        'sourceKey': record.get('sourceKey'),
        'error': record.get('error'),
        'reused': bool(record.get('reused', False)),
    }


def _strip_surrogates(text):
    return ''.join(c for c in text if not (0xD800 <= ord(c) <= 0xDFFF))


def _norm_suggestion(text):
    return ' '.join(text.split()).lower()


def _clean_declined(raw):
    if not isinstance(raw, list):
        return []
    cleaned = []
    seen = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = _strip_surrogates(item).strip()[:MAX_DECLINED_ITEM_CHARS]
        if not text:
            continue
        norm = _norm_suggestion(text)
        if norm in seen:
            continue
        seen.add(norm)
        cleaned.append(text)
        if len(cleaned) >= MAX_DECLINED_ITEMS:
            break
    return cleaned


class PromptSuggestions:
    def __init__(self, service):
        self.service = service
        self.records = {}
        self.draft_records: OrderedDict[tuple, dict] = OrderedDict()
        self.jobs = set()
        self.closed = False
        self.helper_pool = HelperWorkerPool(self.service.data_dir)
        self._manager = None
        db = service.db
        for trigger in _LEGACY_TRIGGERS:
            db.execute(f'DROP TRIGGER IF EXISTS {trigger}')
        db.execute('DROP INDEX IF EXISTS suggestion_success_owner')
        db.execute('DROP INDEX IF EXISTS suggestion_success_lru')
        db.execute('DROP INDEX IF EXISTS suggestion_success_principal_lru')
        for table in _LEGACY_TABLES:
            db.execute(f'DROP TABLE IF EXISTS {table}')
        db.execute(
            '''CREATE TABLE IF NOT EXISTS suggestion_cache (
                session_id TEXT PRIMARY KEY,
                source_key TEXT NOT NULL,
                suggestion TEXT,
                updated_at REAL NOT NULL
            )'''
        )
        db.commit()

    @property
    def manager(self):
        catalog = getattr(getattr(self.service, 'management', None), 'provider_catalog', None)
        if self._manager is None:
            from .setup import SetupManager
            self._manager = SetupManager(
                self.service.data_dir,
                global_only=True,
                allow_missing_workspace=True,
                catalog=catalog,
                helper_pool=self.helper_pool,
            )
        elif catalog is not None:
            self._manager.catalog = catalog
        return self._manager

    def _draft_owner(self):
        browser = BROWSER.get()
        principal = browser.get('principal') if isinstance(browser, dict) else None
        clients = getattr(self.service, 'clients', None)
        client_id = clients.current.get() if clients is not None and hasattr(clients, 'current') else None
        return (principal, client_id)

    def _prune_draft_records(self):
        now = time.monotonic()
        expired = [
            rid for rid, rec in self.draft_records.items()
            if rec.get('status') != 'pending' and (now - rec.get('updatedAt', 0.0)) > _DRAFT_RECORD_TTL_SECONDS
        ]
        for rid in expired:
            self.draft_records.pop(rid, None)
        while len(self.draft_records) > _DRAFT_RECORD_LIMIT:
            oldest_id, oldest = next(iter(self.draft_records.items()))
            self.draft_records.pop(oldest_id, None)
            task = oldest.get('task')
            if task and not task.done():
                task.cancel()

    def _lookup_draft_record(self, request_id, sid, owner):
        if not request_id:
            return None
        key = (owner, request_id)
        record = self.draft_records.get(key)
        if record is None or record.get('sessionId') != sid:
            return None
        self.draft_records.move_to_end(key)
        return record

    def _default_workspace(self):
        selected_wid = self.service.state.get('selectedWorkspaceId')
        if selected_wid:
            for ws in self.service.state.get('workspaces') or ():
                if isinstance(ws, dict) and ws.get('id') == selected_wid and ws.get('path'):
                    return ws['path']
        return str(self.service.data_dir)

    def observe_message(self, session, message):
        """Cancel any stale in-flight ghost suggestion when a new assistant reply lands.

        Draft-assistance requests live in ``draft_records`` and stay independent so
        composing/queuing a message while a turn finishes is never silently aborted.
        """
        sid = session.get('id') if isinstance(session, dict) else None
        if not sid:
            return
        record = self.records.pop(sid, None)
        if record and record.get('task') and not record['task'].done():
            record['task'].cancel()

    def observe_shared_completion(self, session, message, turn, delivery):
        """Shared conversation completion clears stale in-memory suggestion state."""
        try:
            self.observe_message(session, message)
        except Exception:
            return

    def _session_messages(self, session):
        """Read bounded public messages for a session without hydrating full history."""
        if session.get('historyManaged') is True:
            try:
                page = self.service.history.windows.public_native_tail(session)
                if page and page.get('items'):
                    return page['items']
            except (OSError, ValueError):
                pass
        rows = dict.get(session, 'messages', ())
        if rows:
            return rows
        try:
            cold = self.service.history.windows._cold_source(session)
            if cold is not None:
                page, _ = self.service.history.windows.public_saved_tail(session, cold)
                if page and page.get('items'):
                    return page['items']
        except (OSError, ValueError):
            pass
        return ()

    def _system_prompt(self, cfg):
        prompt_text = cfg.get('suggestion_prompt') or DEFAULT_SUGGESTION_PROMPT
        return prompt_text + '\n\n' + SUGGESTION_OUTPUT_CONTRACT

    def _draft_system_prompt(self):
        return DEFAULT_DRAFT_ASSIST_PROMPT + '\n\n' + DRAFT_ASSIST_OUTPUT_CONTRACT

    async def _complete(self, workspace, prompt, cfg):
        return await complete_helper(
            self.manager,
            workspace,
            prompt=prompt,
            system_prompt=self._system_prompt(cfg),
            max_output_tokens=DEFAULT_HELPER_MAX_OUTPUT_TOKENS,
            timeout=_GHOST_TIMEOUT_SECONDS,
        )

    async def _complete_draft(self, workspace, prompt, cfg):
        return await complete_helper(
            self.manager,
            workspace,
            prompt=prompt,
            system_prompt=self._draft_system_prompt(),
            max_output_tokens=DRAFT_HELPER_MAX_OUTPUT_TOKENS,
            timeout=_DRAFT_TIMEOUT_SECONDS,
        )

    async def dispatch(self, action, args, origin, admission_check=None):
        if origin not in {'ui', 'user'}:
            raise AppError('Suggested messages are only available from the UI.', 403)
        sid = args.get('sessionId')
        request_id = args.get('requestId')
        owner = self._draft_owner()

        async with self.service.lock:
            if admission_check:
                admission_check()
            self._prune_draft_records()

            if action == 'session.suggestion.cancel':
                draft_rec = self._lookup_draft_record(request_id, sid, owner)
                if draft_rec is not None:
                    task = draft_rec.get('task')
                    if task and not task.done():
                        task.cancel()
                    if draft_rec['status'] == 'pending':
                        draft_rec.update(status='idle', suggestion=None, error=None, updatedAt=time.monotonic())
                    return _wire(draft_rec)
                if sid:
                    record = self.records.get(sid)
                    if record and (request_id is None or record['requestId'] == request_id):
                        task = record.get('task')
                        if task and not task.done():
                            task.cancel()
                        if record['status'] == 'pending':
                            record.update(status='idle', suggestion=None, error=None)
                        return _wire(record)
                return _wire({'sessionId': sid, 'requestId': request_id, 'status': 'idle'})

            cfg = read_settings(self.manager, str(self.service.data_dir))

            if action == 'session.suggestion.status':
                # Private draft-assist records require exact requestId + owner + sessionId match
                # and remain pollable even when automatic suggestions are off (Option A).
                draft_rec = self._lookup_draft_record(request_id, sid, owner)
                if draft_rec is not None:
                    return _wire(draft_rec)
                if sid:
                    record = self.records.get(sid)
                    if record and (request_id is None or record['requestId'] == request_id):
                        # Return active/settled manual records even if automatic suggestions are off.
                        if record.get('manual') or cfg['suggested_messages']:
                            return _wire(record)
                if not cfg['suggested_messages']:
                    return _wire({'sessionId': sid, 'requestId': request_id, 'status': 'disabled'})
                if sid and request_id is None:
                    row = self.service.db.execute(
                        'SELECT source_key, suggestion FROM suggestion_cache WHERE session_id=?',
                        (sid,),
                    ).fetchone()
                    if row is not None:
                        return _wire({
                            'sessionId': sid,
                            'requestId': None,
                            'status': 'ready' if row[1] else 'empty',
                            'suggestion': row[1],
                            'sourceKey': row[0],
                            'reused': True,
                        })
                return _wire({'sessionId': sid, 'requestId': request_id, 'status': 'idle'})

            # action == 'session.suggestion.request'
            req_id = request_id or uuid.uuid4().hex
            if self.closed or self.service.closed:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'idle'})

            manual = bool(args.get('manual', False))
            raw_draft = args.get('draft') if manual else None
            draft = _strip_surrogates(raw_draft).strip() if isinstance(raw_draft, str) else ''
            declined = _clean_declined(args.get('declined')) if manual else []

            # Path A: Explicit State 3 draft assistance (allowed when auto-suggest is off,
            # on Turn 0 with no sessionId, and on busy/working sessions).
            if manual and draft:
                resolved = resolve_helper_model(self.manager, str(self.service.data_dir))
                if not resolved['configured']:
                    return _wire({
                        'sessionId': sid,
                        'requestId': req_id,
                        'status': 'failed',
                        'error': 'Configure an AI connection in Settings to use suggestion help.',
                    })
                excerpt = ''
                workspace = self._default_workspace()
                if sid is not None:
                    session = self.service._session(sid, hydrate=False)
                    if not is_top_level(session) or session.get('archived') or session.get('_deleting'):
                        return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'idle'})
                    rows = self._session_messages(session)
                    excerpt = extract_recent_conversation(rows, max_exchanges=4, max_chars=12_000)
                    workspace = session.get('workspace') or workspace

                # Cancel any prior in-flight draft request for the same owner & session.
                for existing in self.draft_records.values():
                    if existing.get('owner') == owner and existing.get('sessionId') == sid and existing.get('status') == 'pending':
                        old_task = existing.get('task')
                        if old_task and not old_task.done():
                            old_task.cancel()
                        existing.update(status='idle', suggestion=None, error=None, updatedAt=time.monotonic())

                prompt = build_draft_assist_prompt(draft, excerpt=excerpt, declined=declined)
                draft_key = (owner, req_id)
                record = {
                    'sessionId': sid,
                    'requestId': req_id,
                    'status': 'pending',
                    'suggestion': None,
                    'sourceKey': None,
                    'error': None,
                    'reused': False,
                    'owner': owner,
                    'updatedAt': time.monotonic(),
                }
                task = asyncio.create_task(self._run_draft(draft_key, record, workspace, prompt, cfg))
                record['task'] = task
                self.draft_records[draft_key] = record
                self.draft_records.move_to_end(draft_key)
                self._prune_draft_records()
                self.jobs.add(task)
                task.add_done_callback(self._done)
                return _wire(record)

            # Path B: Ghost suggestion (automatic or manual blank-composer / retry).
            if not sid:
                return _wire({'sessionId': None, 'requestId': req_id, 'status': 'idle'})
            if not manual and not cfg['suggested_messages']:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'disabled'})

            resolved = resolve_helper_model(self.manager, str(self.service.data_dir))
            if not resolved['configured']:
                return _wire({
                    'sessionId': sid,
                    'requestId': req_id,
                    'status': 'failed',
                    'error': 'Configure an AI connection in Settings to enable suggested messages.',
                })

            session = self.service._session(sid, hydrate=False)
            if (not is_top_level(session) or session.get('archived') or session.get('_deleting')
                    or session.get('status') not in {'idle', 'ready'}):
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'idle'})

            rows = self._session_messages(session)
            # Only suggest a next human message when the latest public turn is a completed assistant reply.
            last_public = next(
                (row for row in reversed(rows)
                 if isinstance(row, dict) and row.get('role') in {'user', 'assistant'}
                 and not row.get('partial') and not row.get('ephemeral') and not row.get('private')
                 and not row.get('observation')),
                None,
            )
            if last_public is None:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'empty'})
            if last_public.get('role') != 'assistant':
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'idle'})

            expected_last_id = args.get('expectedLastMessageId')
            if expected_last_id and last_public.get('id') != expected_last_id:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'idle'})

            excerpt = extract_recent_conversation(rows)
            if not excerpt:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'empty'})

            cfg_key = digest([
                cfg['mode'], cfg['provider'], cfg['model'], cfg['effort'],
                self._system_prompt(cfg), resolved['provider'], resolved['model'],
            ])
            source_key = digest([sid, cfg_key, excerpt])

            # Resolve pending ownership BEFORE cache reuse so an automatic request
            # cannot overwrite a pending manual regeneration with an older cached ghost.
            existing = self.records.get(sid)
            if not manual and existing is not None and existing['status'] == 'pending' and existing['sourceKey'] == source_key:
                return _wire(existing)

            cached = self.service.db.execute(
                'SELECT source_key, suggestion FROM suggestion_cache WHERE session_id=?',
                (sid,),
            ).fetchone()
            if cached is not None and cached[0] == source_key:
                if (not manual) or (not declined and cached[1]):
                    if existing is not None:
                        old_task = existing.get('task')
                        if old_task and not old_task.done():
                            old_task.cancel()
                    record = {
                        'sessionId': sid,
                        'requestId': req_id,
                        'status': 'ready' if cached[1] else 'empty',
                        'suggestion': cached[1],
                        'sourceKey': source_key,
                        'error': None,
                        'reused': True,
                        'manual': manual,
                    }
                    self.records[sid] = record
                    return _wire(record)

            if existing is not None:
                old_task = existing.get('task')
                if old_task and not old_task.done():
                    old_task.cancel()

            record = {
                'sessionId': sid,
                'requestId': req_id,
                'status': 'pending',
                'suggestion': None,
                'sourceKey': source_key,
                'error': None,
                'reused': False,
                'manual': manual,
                'hasDeclined': bool(declined),
                'declinedNorms': frozenset(_norm_suggestion(item) for item in declined),
            }
            workspace = session.get('workspace') or str(self.service.data_dir)
            prompt = build_suggestion_prompt(excerpt, declined=declined)
            task = asyncio.create_task(self._run(record, workspace, prompt, cfg))
            record['task'] = task
            self.records[sid] = record
            self.jobs.add(task)
            task.add_done_callback(self._done)
            return _wire(record)

    def _done(self, task):
        self.jobs.discard(task)
        if not task.cancelled():
            task.exception()

    async def _run(self, record, workspace, prompt, cfg):
        sid = record['sessionId']
        try:
            result = await self._complete(workspace, prompt, cfg)
            suggestion = parse_suggestion_response(result.get('text', ''), multiline=False)
            async with self.service.lock:
                if self.records.get(sid) is not record or record['status'] != 'pending':
                    return
                record.update(
                    status='ready' if suggestion else 'empty',
                    suggestion=suggestion,
                    error=None,
                )
                # On a declined-list retry that yields empty OR repeats a declined alternative,
                # preserve the last usable cached suggestion instead of clobbering it.
                repeated = (
                    suggestion is not None
                    and _norm_suggestion(suggestion) in record.get('declinedNorms', ())
                )
                if not repeated and (suggestion is not None or not record.get('hasDeclined')):
                    with self.service.db:
                        self.service.db.execute(
                            'INSERT OR REPLACE INTO suggestion_cache (session_id, source_key, suggestion, updated_at) '
                            'VALUES (?, ?, ?, ?)',
                            (sid, record['sourceKey'], suggestion, time.time()),
                        )
        except asyncio.CancelledError:
            if record['status'] == 'pending':
                record.update(status='idle', suggestion=None, error=None)
        except Exception as exc:
            if record['status'] == 'pending':
                record.update(status='failed', suggestion=None, error=str(exc) or type(exc).__name__)

    async def _run_draft(self, draft_key, record, workspace, prompt, cfg):
        try:
            result = await self._complete_draft(workspace, prompt, cfg)
            suggestion = parse_suggestion_response(result.get('text', ''), multiline=True)
            async with self.service.lock:
                if self.draft_records.get(draft_key) is not record or record['status'] != 'pending':
                    return
                record.update(
                    status='ready' if suggestion else 'empty',
                    suggestion=suggestion,
                    error=None,
                    updatedAt=time.monotonic(),
                )
        except asyncio.CancelledError:
            if record['status'] == 'pending':
                record.update(status='idle', suggestion=None, error=None, updatedAt=time.monotonic())
        except Exception as exc:
            if record['status'] == 'pending':
                record.update(
                    status='failed',
                    suggestion=None,
                    error=str(exc) or type(exc).__name__,
                    updatedAt=time.monotonic(),
                )

    def invalidate(self, *, clear_cache=True, session_id=None):
        if clear_cache:
            with self.service.db:
                if session_id:
                    self.service.db.execute('DELETE FROM suggestion_cache WHERE session_id=?', (session_id,))
                else:
                    self.service.db.execute('DELETE FROM suggestion_cache')
        if session_id is None:
            from .chat_helpers import clear_rejected_auto_efforts
            clear_rejected_auto_efforts()
            self.helper_pool.invalidate()
        targets = [session_id] if session_id else list(self.records)
        for sid in targets:
            record = self.records.pop(sid, None)
            if record and record.get('task') and not record['task'].done():
                record['task'].cancel()
        draft_targets = [
            rid for rid, rec in list(self.draft_records.items())
            if session_id is None or rec.get('sessionId') == session_id
        ]
        for rid in draft_targets:
            rec = self.draft_records.pop(rid, None)
            if rec and rec.get('task') and not rec['task'].done():
                rec['task'].cancel()

    async def close(self):
        self.closed = True
        self.invalidate(clear_cache=False)
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        self.records.clear()
        self.draft_records.clear()
        if self._manager is not None:
            await self._manager.close()
        else:
            await self.helper_pool.close()
