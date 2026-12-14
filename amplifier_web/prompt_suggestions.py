"""Simple suggested-message generation backed by Chat helpers and a single cache table."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
import time
import uuid

from .chat_helpers import (
    DEFAULT_HELPER_MAX_OUTPUT_TOKENS,
    DEFAULT_SUGGESTION_PROMPT,
    SUGGESTION_OUTPUT_CONTRACT,
    complete_helper,
    digest,
    extract_recent_conversation,
    parse_suggestion_response,
    read_settings,
    resolve_helper_model,
)
from .errors import AppError
from .session_navigation import is_top_level

# Set by the authenticated HTTP adapter for signed-in browser checks.
BROWSER = ContextVar('suggestion_browser', default=None)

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
            'Request a suggested next message for an idle conversation using Chat helpers.',
            schema(
                {
                    'sessionId': string(200),
                    'requestId': string(100),
                    'expectedLastMessageId': string(200),
                },
                ['sessionId'],
            ),
        ),
        'session.suggestion.status': (
            'Read the current suggested-message status for a conversation.',
            schema({'sessionId': string(200), 'requestId': string(100)}, ['sessionId']),
        ),
        'session.suggestion.cancel': (
            'Cancel any in-flight suggested-message request for a conversation.',
            schema({'sessionId': string(200), 'requestId': string(100)}, ['sessionId']),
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


class PromptSuggestions:
    def __init__(self, service):
        self.service = service
        self.records = {}
        self.jobs = set()
        self.closed = False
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
                self.service.data_dir, global_only=True, allow_missing_workspace=True, catalog=catalog
            )
        elif catalog is not None:
            self._manager.catalog = catalog
        return self._manager

    def observe_message(self, session, message):
        """Cancel any stale in-flight suggestion when a new assistant reply lands."""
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

    async def _complete(self, workspace, excerpt, cfg):
        return await complete_helper(
            self.manager,
            workspace,
            prompt=excerpt,
            system_prompt=self._system_prompt(cfg),
            max_output_tokens=DEFAULT_HELPER_MAX_OUTPUT_TOKENS,
            timeout=30,
        )

    async def dispatch(self, action, args, origin, admission_check=None):
        if origin not in {'ui', 'user'}:
            raise AppError('Suggested messages are only available from the UI.', 403)
        sid = args['sessionId']
        request_id = args.get('requestId')

        async with self.service.lock:
            if admission_check:
                admission_check()

            if action == 'session.suggestion.cancel':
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
            if not cfg['suggested_messages']:
                return _wire({'sessionId': sid, 'requestId': request_id, 'status': 'disabled'})

            if action == 'session.suggestion.status':
                record = self.records.get(sid)
                if record and (request_id is None or record['requestId'] == request_id):
                    return _wire(record)
                if request_id is None:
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

            excerpt = extract_recent_conversation(rows)
            if not excerpt:
                return _wire({'sessionId': sid, 'requestId': req_id, 'status': 'empty'})

            cfg_key = digest([
                cfg['mode'], cfg['provider'], cfg['model'], cfg['effort'],
                self._system_prompt(cfg), resolved['provider'], resolved['model'],
            ])
            source_key = digest([sid, cfg_key, excerpt])

            cached = self.service.db.execute(
                'SELECT source_key, suggestion FROM suggestion_cache WHERE session_id=?',
                (sid,),
            ).fetchone()
            if cached is not None and cached[0] == source_key:
                record = {
                    'sessionId': sid,
                    'requestId': req_id,
                    'status': 'ready' if cached[1] else 'empty',
                    'suggestion': cached[1],
                    'sourceKey': source_key,
                    'error': None,
                    'reused': True,
                }
                self.records[sid] = record
                return _wire(record)

            existing = self.records.get(sid)
            if existing is not None:
                if existing['status'] == 'pending' and existing['sourceKey'] == source_key:
                    return _wire(existing)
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
            }
            workspace = session.get('workspace') or str(self.service.data_dir)
            task = asyncio.create_task(self._run(record, workspace, excerpt, cfg))
            record['task'] = task
            self.records[sid] = record
            self.jobs.add(task)
            task.add_done_callback(self._done)
            return _wire(record)

    def _done(self, task):
        self.jobs.discard(task)
        if not task.cancelled():
            task.exception()

    async def _run(self, record, workspace, excerpt, cfg):
        sid = record['sessionId']
        try:
            result = await self._complete(workspace, excerpt, cfg)
            suggestion = parse_suggestion_response(result.get('text', ''))
            async with self.service.lock:
                if self.records.get(sid) is not record or record['status'] != 'pending':
                    return
                record.update(
                    status='ready' if suggestion else 'empty',
                    suggestion=suggestion,
                    error=None,
                )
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

    def invalidate(self, *, clear_cache=True, session_id=None):
        if clear_cache:
            with self.service.db:
                if session_id:
                    self.service.db.execute('DELETE FROM suggestion_cache WHERE session_id=?', (session_id,))
                else:
                    self.service.db.execute('DELETE FROM suggestion_cache')
        targets = [session_id] if session_id else list(self.records)
        for sid in targets:
            record = self.records.pop(sid, None)
            if record and record.get('task') and not record['task'].done():
                record['task'].cancel()

    async def close(self):
        self.closed = True
        self.invalidate(clear_cache=False)
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        self.records.clear()
        if self._manager is not None:
            await self._manager.close()
