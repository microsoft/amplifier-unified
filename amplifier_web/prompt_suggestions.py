"""Private app utility requests, independent of conversation execution."""
import asyncio
from collections import OrderedDict
from contextvars import ContextVar
import time
import uuid
import json
import math
import re
import sqlite3

from .errors import AppError
from .suggestion_settings import digest, input_budget, selected
from .suggestion_source import Unavailable, capture, snapshot, witness, eligible, changed_component, SOURCE_REASONS
from .suggestion_provider import (failure, FAILURE_REASONS, format_message, INSTRUCTION,
                                  parse, TARGET_INPUT_TOKENS, transcript_budget)

MAX_RETAINED = 128
TTL = 60
DEADLINE = 15
MAX_MIGRATION_PROOFS = 128
CACHE_ENTRY_BYTES = 4096
USAGE_FIELDS = frozenset({'input_tokens', 'output_tokens', 'total_tokens',
                          'cache_read_input_tokens', 'cache_creation_input_tokens'})
CURRENT_REASONS = frozenset('current_' + name for name in (
    'closed', 'auth', 'epoch', 'audience', 'selected', 'config', 'preference', 'session',
    'archived', 'deleting', 'eligibility', 'busy', 'sourcewitness')) | SOURCE_REASONS
STALE_REASONS = CURRENT_REASONS | {'capture_source_changed', 'current_invalidated'}
PROVIDER_REASONS = frozenset({'custom_source_not_prepared', 'runtime_not_prepared',
                              'qualified_source_mismatch'}) | FAILURE_REASONS | STALE_REASONS
DEFERRED_REASONS = frozenset({'conversation_unavailable', 'conversation_busy',
                              'transcript_unavailable', 'input_not_settled', 'capture_source_changed'})
READINESS_REASONS = DEFERRED_REASONS | {'conversation_ineligible'}
# Set only by the authenticated HTTP adapter, never action arguments or client
# registration. The closure rechecks cookie expiry/sign-out after async work.
BROWSER = ContextVar('suggestion_browser', default=None)


def definitions(schema, string):
    owner = {'sessionId': string(200), 'requestId': {**string(100), 'minLength': 1}}
    return {
        'session.suggestion.request': (
            'Request one private app-model suggestion from bounded display transcript. '
            'Requires the attached browser displaying this chat. Never sends a chat turn.',
            schema({**owner, 'expectedLastMessageId': string(200)})),
        'session.suggestion.restore': (
            'Restore one matching saved suggestion for this authenticated selected chat. '
            'Never starts inference or creates a paid request.',
            schema({**owner, 'expectedLastMessageId': string(200)})),
        'session.suggestion.status': (
            'Read this browser’s private suggestion receipt. Never starts or retries inference.',
            schema(owner)),
        'session.suggestion.cancel': (
            'Withdraw this browser’s suggestion and cancel its owned utility call. '
            'Exact authenticated ownership still permits cancellation after leaving the chat. '
            'Cancellation does not undo provider effects; no automatic retry.',
            schema(owner)),
    }


class PromptSuggestions:
    def __init__(self, service):
        self.service = service
        self.records = OrderedDict()
        self.jobs = set()
        self.closed = False
        self._manager = None
        # Retain fixed-size, indexed content-free claims. Candidate memory is
        # bounded separately; historical claims neither load into memory nor
        # impose a lifetime request quota. Never age out uncertain paid effects.
        service.db.execute('CREATE TABLE IF NOT EXISTS suggestion_requests '
                           '(identity TEXT PRIMARY KEY, source TEXT NOT NULL UNIQUE)')
        # Old hashes have no recoverable owner/outcome and may contain a
        # process-salted discovery identity. Never treat a new-domain miss as
        # proof that an old input was unpaid. Record one exact migration fence.
        service.db.execute('''CREATE TABLE IF NOT EXISTS suggestion_cache_policy (
            version INTEGER PRIMARY KEY CHECK(version=1), legacy INTEGER NOT NULL,
            command_floor INTEGER NOT NULL)''')
        if not service.db.execute('SELECT 1 FROM suggestion_cache_policy WHERE version=1').fetchone():
            legacy = bool(service.db.execute('SELECT 1 FROM suggestion_requests LIMIT 1').fetchone())
            has_commands = service.db.execute("SELECT 1 FROM sqlite_master WHERE name='commands'").fetchone()
            floor = service.db.execute('SELECT COALESCE(MAX(rowid),0) FROM commands').fetchone()[0] if has_commands else 0
            service.db.execute('INSERT INTO suggestion_cache_policy VALUES (1,?,?)', (legacy, floor))
        service.db.execute('''CREATE TABLE IF NOT EXISTS suggestion_fresh_completion (
            session_id TEXT PRIMARY KEY, message_key TEXT NOT NULL, observed INTEGER NOT NULL)''')
        # Separate from client_views/drafts and state_records/shared readback.
        # No input bodies, request IDs, provider config or credentials persist.
        service.db.execute('''CREATE TABLE IF NOT EXISTS suggestion_success_cache (
            principal TEXT NOT NULL, session_id TEXT NOT NULL, input_key TEXT NOT NULL,
            value TEXT NOT NULL, used_at INTEGER NOT NULL,
            PRIMARY KEY(principal, session_id))''')
        service.db.execute('DROP INDEX IF EXISTS suggestion_success_lru')
        service.db.execute('DROP INDEX IF EXISTS suggestion_success_principal_lru')
        service.db.execute('CREATE INDEX IF NOT EXISTS suggestion_success_owner '
                           'ON suggestion_success_cache(session_id)')
        # Canonical deletion/archive/Stop writes clean bodies in the same DB
        # transaction. No dependency on resident session membership or hydration.
        if service.db.execute("SELECT 1 FROM sqlite_master WHERE name='state_records'").fetchone():
            service.db.execute('''CREATE TRIGGER IF NOT EXISTS suggestion_success_session_delete
                AFTER DELETE ON state_records WHEN OLD.kind='session'
                BEGIN DELETE FROM suggestion_success_cache WHERE session_id=OLD.id;
                      DELETE FROM suggestion_fresh_completion WHERE session_id=OLD.id; END''')
            # Replace the prior trigger in the constructor's existing commit,
            # not with executescript (which would commit preceding recovery).
            if not service.db.in_transaction:
                service.db.execute('BEGIN')
            service.db.execute('DROP TRIGGER IF EXISTS suggestion_success_session_change')
            service.db.execute('''CREATE TRIGGER IF NOT EXISTS suggestion_success_session_change_v2
                AFTER UPDATE OF value ON state_records WHEN NEW.kind='session' AND (
                    NEW.value='null' OR json_extract(NEW.value,'$.archived')=1 OR
                    json_extract(NEW.value,'$._deleting')=1 OR
                    CASE WHEN json_valid(OLD.value) THEN
                        COALESCE(json_extract(NEW.value,'$.interruptionRevision'),0) !=
                        COALESCE(json_extract(OLD.value,'$.interruptionRevision'),0)
                    ELSE 1 END)
                BEGIN DELETE FROM suggestion_success_cache WHERE session_id=NEW.id;
                      DELETE FROM suggestion_fresh_completion WHERE session_id=NEW.id; END''')
        service.db.commit()

    def observe_shared_completion(self, session, message, turn, delivery):
        """Optional proof cannot turn an accepted shared reply into UNKNOWN."""
        db = self.service.db
        try:
            # Keep RELEASE from committing ahead of the conversation's own
            # publication when this optional observer starts the transaction.
            if not db.in_transaction:
                db.execute('BEGIN')
            db.execute('SAVEPOINT suggestion_shared_completion')
            try:
                self.observe_message(session, message, shared_completion=(turn, delivery))
                db.execute('RELEASE suggestion_shared_completion')
            except Exception:
                # Undo only the optional proof (including an insert followed by
                # failed trimming), never the enclosing conversation transaction.
                db.execute('ROLLBACK TO suggestion_shared_completion')
                db.execute('RELEASE suggestion_shared_completion')
                raise
        except Exception:
            # No retry or inference. The shared owner must still capture the
            # completed assistant and settle its original accepted delivery.
            return

    def observe_message(self, session, message, *, shared_completion=None):
        """Exact host-observed response to a newly admitted UI input, not text/time inference."""
        input_id = message.get('inputId')
        if (message.get('role') != 'assistant' or (not input_id and shared_completion is None)
                or message.get('source') not in {'amplifier', 'external'} or message.get('partial')):
            return
        db = self.service.db
        legacy, floor = db.execute('SELECT legacy,command_floor FROM suggestion_cache_policy WHERE version=1').fetchone()
        if not legacy:
            return
        source_post = None
        if shared_completion is not None:
            # Only the synchronous shared settlement owner supplies this pair;
            # it is never an action argument or a field of the published DTO.
            # Keep the peer reply's own future participation input identity.
            from .shared_conversation import is_shared
            from .suggestion_source import speaker
            turn, delivery = shared_completion
            shared = self.service.external_conversations.shared
            if (not is_shared(session) or message.get('source') != 'external' or input_id is not None
                    or not shared._valid(session, turn) or turn.retiring
                    or not turn.attempted or not turn.speaking
                    or delivery.get('id') != turn.delivery_id or delivery.get('state') != 'sending'
                    or delivery.get('agentId') != turn.agent_id or message.get('agentId') != turn.agent_id
                    or delivery.get('inputId') != turn.input_id
                    or delivery.get('interruptionRevision') != turn.revision
                    or delivery.get('sourceMessageId') != message.get('sourceMessageId')):
                return
            # The canonical source must still be in the bounded resident suffix.
            # Do not hydrate/scan history or follow a peer reply back to a human.
            tail = dict.get(session, 'messages', ())[-100:]
            sources = [row for row in tail if row.get('id') == delivery.get('sourceMessageId')
                       or row.get('inputId') == turn.input_id]
            if len(sources) != 1:
                return
            source = sources[0]
            if (source.get('id') != delivery.get('sourceMessageId')
                    or not isinstance(turn.input_id, str) or not turn.input_id
                    or source.get('inputId') != turn.input_id or source.get('role') != 'user'
                    or source.get('inputOrigin') != 'ui' or speaker(source)['kind'] != 'human'
                    or source.get('partial') or source.get('private') or source.get('ephemeral')
                    or source.get('observation') or source.get('visibility') in {'internal', 'developer'}
                    or source.get('interruptionRevision') != turn.revision
                    or source.get('delivery') != {'status': 'accepted', 'scope': 'conversation'}):
                return
            metadata = source.get('metadata') or {}
            if not isinstance(metadata, dict) or any(metadata.get(key) for key in (
                    'private', 'ephemeral', 'amplifier_visible_reference', 'amplifier_recovery_reference')):
                return
            input_id = source['inputId']
            source_post = source.get('navigationPost')
            if not isinstance(source_post, dict) or source_post.get('disposition') == 'rejected':
                return
        # Exact indexed receipt, never an event/transcript scan. Host command
        # row identity is post-migration; message-provided timestamps prove nothing.
        row = db.execute('SELECT rowid,receipt FROM commands WHERE id=?', (input_id,)).fetchone()
        if row is None or row[0] <= floor:
            return
        if shared_completion is not None:
            from .message_delivery import receipt_delivery
            if receipt_delivery(row[1], session['id'], input_id) != 'accepted':
                return
        try:
            receipt = json.loads(row[1])
        except (ValueError, TypeError):
            return
        if not isinstance(receipt, dict):
            return
        post = receipt.get('navigationPost') or {}
        # navigationPost is authored only by ordinary host-trusted UI send,
        # not caller fields, imported history or an agent-origin command.
        if (receipt.get('accepted') is not True or receipt.get('inputId') != input_id
                or receipt.get('sessionId') != session['id'] or not isinstance(post, dict)
                or post.get('sessionId') != session['id'] or post.get('inputId') != input_id
                or not isinstance(post.get('fence'), str) or not post['fence']
                or post.get('disposition') == 'rejected'):
            return
        if source_post is not None and any(source_post.get(key) != post[key]
                                           for key in ('sessionId', 'inputId', 'fence')):
            return
        db.execute('INSERT OR REPLACE INTO suggestion_fresh_completion VALUES (?,?,?)',
                   (session['id'], digest(message['id']), time.time_ns()))
        db.execute('''DELETE FROM suggestion_fresh_completion WHERE rowid IN (
            SELECT rowid FROM suggestion_fresh_completion ORDER BY observed DESC,rowid DESC LIMIT -1 OFFSET ?)''',
                   (MAX_MIGRATION_PROOFS,))
        # The caller commits this alongside the canonical assistant message.

    def _migration_allows(self, record, rows):
        db = self.service.db
        legacy = db.execute('SELECT legacy FROM suggestion_cache_policy WHERE version=1').fetchone()[0]
        if not legacy:
            return True
        proof = db.execute('SELECT message_key FROM suggestion_fresh_completion WHERE session_id=?',
                           (record['sessionId'],)).fetchone()
        return bool(proof and rows and proof[0] == digest(rows[-1]['id']))

    @property
    def manager(self):
        catalog = getattr(getattr(self.service, 'management', None), 'provider_catalog', None)
        if self._manager is None:
            from .setup import SetupManager
            self._manager = SetupManager(self.service.data_dir, global_only=True, catalog=catalog)
        elif catalog is not None:
            # Early headless settings reads can precede Management assembly.
            # Borrow its real app-wide discovery owner once available; closing
            # this utility manager never closes a catalog supplied by its host.
            self._manager.catalog = catalog
        return self._manager

    def settings(self):
        return selected(self.manager, str(self.service.data_dir))

    def enabled(self):
        return getattr(self.service, '_state', {}).get('settings', {}).get('suggestedMessages') is True

    def audience(self, sid, origin, *, require_selected=True):
        clients = self.service.clients
        identity, record = clients.current.get(), clients.record()
        browser = BROWSER.get()
        if (origin != 'ui' or not browser or not browser['valid']()
                or not identity or not record or record.get('kind') != 'web'
                or (require_selected and record.get('selectedSessionId') != sid)):
            raise AppError('Prompt suggestions belong to the browser displaying this conversation.', 403)
        # deviceOwner comes from authenticated HTTP attachment, never args.
        # No synthetic tenant ACL: today's app has one authenticated principal.
        return digest([browser['principal'], record.get('deviceOwner', 'local-owner'), identity])

    def _epoch(self):
        from .auth import _epoch_hint, _UNSEEN
        value = _epoch_hint(self.service.data_dir)
        if value is _UNSEEN:
            raise Unavailable('authentication_unavailable')
        return value

    def current(self, record):
        reason = self.current_failure(record)
        if reason is not None:
            # Private finite observation only. Retain the FIRST failed gate,
            # including a final transport grant that later status cannot replay.
            record.setdefault('_currentFailure', reason)
        return reason is None

    def current_failure(self, record):
        dimension = 'current_config'
        try:
            config, provider, revision = self.settings()
            dimension = 'current_audience'
            client = self.service.clients.records.get(record['client'], {})
            if self.closed or self.service.closed:
                return 'current_closed'
            dimension = 'current_auth'
            if not record['authenticated']():
                return dimension
            dimension = 'current_epoch'
            if record['epoch'] != self._epoch():
                return dimension
            dimension = 'current_audience'
            if digest([record['principal'], client.get('deviceOwner', 'local-owner'),
                       record['client']]) != record['audience']:
                return dimension
            if client.get('selectedSessionId') != record['sessionId']:
                return 'current_selected'
            if record['configRevision'] != revision:
                return 'current_config'
            if (record['status'] == 'pending' and not record.get('_restore')
                    and provider and provider.get('sharedCatalogKey')
                    and input_budget(self.manager, provider, config['model'], config.get('prompt', INSTRUCTION))
                    < record['_captureConfig']['_inputBudget']):
                return 'current_config'
            if not self.enabled():
                return 'current_preference'
            dimension = 'current_session'
            session = self.service._session(record['sessionId'], hydrate=False)
            if session.get('archived'):
                return 'current_archived'
            if session.get('_deleting'):
                return 'current_deleting'
            dimension = 'current_eligibility'
            if not eligible(self.service, session):
                return dimension
            if session.get('status') not in {'idle', 'ready'}:
                return 'current_busy'
            dimension = 'current_sourcewitness'
            components = {}
            if witness(self.service, record['sessionId'], record['_captureConfig'], components=components) != record['sourceKey']:
                return changed_component(record.get('_sourceComponents'), components)
            return None
        except (ValueError, KeyError, OSError, AppError):
            return dimension

    @staticmethod
    def wire(record):
        return {key: record.get(key) for key in
                ('requestId', 'sessionId', 'status', 'suggestion', 'sourceKey',
                 'configRevision', 'usage', 'cost', 'reason', 'expiresAt',
                 'retention', 'reused', 'generationId', 'dispatchState')}

    def _defer(self, record, reason):
        # Only a fresh, positively undispatched request can carry retry proof.
        # Historical hash-only claims and paid claims keep their original meaning.
        if record.get('_restoreRequest'):
            # Cache-only reads cannot authorize a new inference request.
            status = ('busy' if reason in {'conversation_busy', 'input_not_settled'}
                      else 'stale' if reason == 'capture_source_changed' else 'unsupported')
            self._finish(record, status, reason=reason)
            return
        if record.get('_cacheOnly') or record.get('_paidKey') or record.get('generationId'):
            self._finish(record, 'expired', reason='prior_attempt_unavailable')
            return
        self._finish(record, 'deferred', reason=reason, dispatchState='not_started')

    def _diagnose(self, record):
        status, reason = record.get('status'), record.get('reason')
        reason = reason if reason in PROVIDER_REASONS | READINESS_REASONS else None
        state = record.get('dispatchState')
        key = status, reason, state
        diagnostics = getattr(self.service, 'diagnostics', None)
        if diagnostics is not None and record.get('_diagnosed') != key:
            record['_diagnosed'] = key
            diagnostics.record('app', {'event': 'app:suggestion', 'data': {
                'status': status, 'errorCode': reason, 'stage': state,
                'sessionId': record['sessionId']}}, session_id=record['sessionId'])

    def _finish(self, record, status, **values):
        if status == 'stale' and 'reason' not in values:
            observed = record.get('_currentFailure')
            values['reason'] = observed if observed in CURRENT_REASONS else 'capture_source_changed'
        record.update(status=status, suggestion=None, retention=None,
                      expiresAt=record.get('_expiresAt', record.get('expiresAt')), **values)
        self._diagnose(record)

    def _ready(self, record):
        record.update(retention='source', expiresAt=None)
        record['expiry'].cancel()

    def _expire(self, record):
        if record['status'] == 'ready':
            return
        self._finish(record, 'expired')
        record.pop('_sourceComponents', None)
        if record.get('task') and not record['task'].done() and not record['task'].cancelling():
            record['task'].cancel()

    def _retire(self, *, reserve=False):
        now = time.monotonic()
        for record in self.records.values():
            if now - record['created'] > TTL and record['status'] not in {'expired', 'ready'}:
                self._expire(record)
        while len(self.records) > MAX_RETAINED - int(reserve):
            key = next((key for key, row in self.records.items()
                        if not row.get('task') or row['task'].done()), None)
            if key is None:
                return
            self.records.pop(key)['expiry'].cancel()

    def _cache_key(self, record, config, rows):
        from .auth import _read_epoch
        session = self.service._session(record['sessionId'], hydrate=False)
        # Catalog discovery has a process salt before runtime qualification.
        # Cache validity instead uses ordinary configured connection identity
        # and saved preference intent, not a disposable discovery/reader owner.
        if 'revision' in config:
            manager, workspace = self.manager, str(self.service.data_dir)
            with manager.read_snapshot(workspace):
                settings = manager.config(workspace).settings.get('prompt_suggestions') or {}
                selection = {key: value for key, value in config.items()
                             if key not in {'revision', '_inputBudget', '_catalogBudget'}}
                binding = manager.catalog_key({'id': config['provider']}, workspace, binding=True)
            config_key = digest([settings, selection, binding])
        else:
            config_key = record['configRevision']  # Injected offline test selection.
        # Paid identity is deliberately less strict than cache eligibility.
        # A Stop/owner/auth change invalidates saved assistance but cannot buy
        # another call for an already-attempted input after discovery restart.
        # A cache refresh/expiry can change the model budget but is not new
        # user intent and cannot pay for the same completion a second time.
        last = rows[-1]
        record['_paidKey'] = digest(['suggestion-plain-completion-v1', record['principal'],
                                     record['sessionId'], config_key, last['id'], last['text']])
        owner = [session.get(key) for key in ('id', 'nativeProject', 'nativeIdentity', 'createdAt',
                                               'interruptionRevision')]
        fields = ['suggestion-success-v1', record['principal'], owner,
                  config_key, _read_epoch(self.service.data_dir), rows]
        if fallback := record.get('_fallbackKey'):
            fields.extend(['excluded-display-tail', fallback])
        return digest(fields)

    @staticmethod
    def _success(value):
        if not isinstance(value, dict) or set(value) != {'status', 'suggestion', 'usage', 'cost', 'generationId'}:
            raise ValueError('Invalid cached result')
        if value['status'] not in {'ready', 'empty'}:
            raise ValueError('Invalid cached result')
        text = parse(json.dumps({'suggestion': value['suggestion']}, ensure_ascii=False))
        if (value['status'] == 'ready') != (text is not None):
            raise ValueError('Invalid cached result')
        if not isinstance(value['generationId'], str) or not re.fullmatch('[0-9a-f]{32}', value['generationId']):
            raise ValueError('Invalid cached result')
        usage = value['usage']
        if usage is not None and (not isinstance(usage, dict) or not set(usage) <= USAGE_FIELDS
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in usage.values())):
            raise ValueError('Invalid cached usage')
        cost = value['cost']
        if cost is not None and (type(cost) not in (int, float) or not math.isfinite(cost) or cost < 0):
            raise ValueError('Invalid cached cost')
        return value

    def _cached(self, record, rows, *, restore=False):
        db = self.service.db
        row = db.execute('''SELECT input_key, CASE WHEN length(CAST(value AS BLOB))<=?
            THEN value END FROM suggestion_success_cache WHERE principal=? AND session_id=?''',
            (CACHE_ENTRY_BYTES, record['principal'], record['sessionId'])).fetchone()
        if row is None:
            return False
        try:
            body = json.loads(row[1])
            budget = body.pop('_inputBudget', None) if isinstance(body, dict) else None
            if budget is not None and (type(budget) is not int or not 0 <= budget <= TARGET_INPUT_TOKENS):
                raise ValueError('Invalid saved transcript budget')
            value = self._success(body)
        except (ValueError, TypeError, OverflowError, RecursionError):
            if not restore:
                self._drop_saved(record)
            return False
        candidate = {**record, '_restore': True}
        config = record['_captureConfig']
        if budget is not None and budget != config['_inputBudget']:
            # Restore uses the original already-paid selection. Expired model
            # metadata changes what a NEW request may send, not this candidate.
            config = {**config, '_inputBudget': budget}
            components, evidence = {}, {}
            saved_rows, tail, key = snapshot(self.service, record['sessionId'], config,
                                             components=components, evidence=evidence)
            candidate.update(_captureConfig=config, _sourceComponents=components,
                             sourceKey=key, _fallbackKey=evidence['fallbackKey'])
            if tail != record['expectedLastMessageId']:
                return False
            match_key = self._cache_key(candidate, config, saved_rows) if saved_rows else None
        else:
            match_key = self._cache_key(record, config, rows) if rows else None
        if match_key != row[0]:
            # A pre-upgrade row has no stored budget; mismatch can be loss of
            # metadata, not supersession. Keep it until a confirmed replacement.
            if rows and not restore and (budget is not None or not record['_captureConfig'].get('_catalogBudget')):
                self._drop_saved(record)
            return False
        if not self.current(candidate):
            return False
        record.update(candidate)
        record.update(value, reason=None, reused=True)
        if record['status'] == 'ready' and not restore:
            self._ready(record)
        return True

    def _drop_saved(self, record):
        db = self.service.db
        with db:
            db.execute('DELETE FROM suggestion_success_cache WHERE principal=? AND session_id=?',
                       (record['principal'], record['sessionId']))

    def _save_success(self, record, result):
        value = self._success({key: result.get(key) if key != 'generationId' else record[key]
                               for key in ('status', 'suggestion', 'usage', 'cost', 'generationId')})
        raw = json.dumps({**value, '_inputBudget': record['_captureConfig']['_inputBudget']},
                         ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(raw.encode()) > CACHE_ENTRY_BYTES:
            raise ValueError('Cached result exceeds budget')
        db = self.service.db
        with db:
            db.execute('INSERT OR REPLACE INTO suggestion_success_cache VALUES (?,?,?,?,?)',
                       (record['principal'], record['sessionId'], record['_cacheKey'], raw, time.time_ns()))
        return value

    def _absence(self, record, source):
        # Content-free dispositions only; no other request/client identity or
        # error prose. SQL alone cannot attest an evicted prior outcome.
        for old in reversed(self.records.values()):
            if (old is not record and old.get('_inputSource') == source
                    and old.get('principal') == record['principal']
                    and old['status'] in {'empty', 'failed', 'timeout', 'cancelled', 'stale', 'unsupported'}):
                return 'prior_attempt_' + old['status']
        return 'prior_attempt_unavailable'

    def _source_failure(self, record, exc):
        reason = str(exc) if isinstance(exc, Unavailable) else 'transcript_unavailable'
        if reason == 'source_changed':
            reason = 'capture_source_changed'
        self._defer(record, reason if reason in DEFERRED_REASONS else 'transcript_unavailable')

    def _claimed(self, key):
        return self.service.db.execute(
            'SELECT 1 FROM suggestion_requests WHERE identity=?', (key,)).fetchone() is not None

    async def dispatch(self, action, args, origin, admission_check=None):
        sid, request_id = args['sessionId'], args['requestId']
        async with self.service.lock:
            if admission_check:
                admission_check()
            # Navigation can precede its best-effort cancellation request.
            # Only cancellation omits display selection; the lookup below
            # remains exact principal/device/client/session/request ownership.
            audience = self.audience(sid, origin, require_selected=action != 'session.suggestion.cancel')
            if 'regenerate' in args:
                raise AppError('Prompt suggestions are automatic only.')
            restore = action == 'session.suggestion.restore'
            if not restore:
                self._retire()
            key = digest([audience, sid, request_id])
            record = self.records.get(key)
            if action in {'session.suggestion.status', 'session.suggestion.cancel'}:
                if record is None:
                    return self.wire(dict(args, status='expired'))
                self.records.move_to_end(key)
                if action.endswith('.cancel') and record['status'] == 'pending':
                    # Withdrawal cancels work, not its already-recorded outcome.
                    # Repeated cancellation must not interrupt owned cleanup.
                    self._finish(record, 'cancelled')
                    if record.get('task') and not record['task'].cancelling():
                        record['task'].cancel()
                elif record['status'] in {'pending', 'ready'} and not self.current(record):
                    # A completed READY still needs fresh display authority,
                    # including on cancel after navigation. Never return its
                    # body merely because cancellation omits selected-chat admission.
                    self._finish(record, 'stale')
                    if record.get('task') and not record['task'].cancelling():
                        record['task'].cancel()
                return self.wire(record)
            if record is not None:
                if record.get('expectedLastMessageId') != args['expectedLastMessageId']:
                    raise AppError('This suggestion request ID has different inputs.', 409)
                if restore:
                    if not record.get('_restoreBinding'):
                        return self.wire(dict(args, status='empty', reason='restore_no_match', reused=False))
                    # Repeating a restore never reads the current cache again.
                    # The same private binding must pass its own currentness
                    # checks and keeps its original finite expiry, if any.
                    if record['status'] == 'empty' and time.monotonic() - record['created'] > TTL:
                        self._expire(record)
                    elif record['status'] in {'ready', 'empty'} and not self.current(record):
                        self._finish(record, 'stale')
                    return self.wire(record)
                self.records.move_to_end(key)
                if record['status'] in {'pending', 'ready'} and not self.current(record):
                    self._finish(record, 'stale')
                    if record.get('task') and not record['task'].cancelling():
                        record['task'].cancel()
                return self.wire(record)
            if restore and self._claimed(key):
                # A retired request receipt does not release its ID for a
                # different generation, including a read-only cache hit.
                return self.wire(dict(args, status='empty', reason='restore_no_match', reused=False))
            record = {**args,
                      'audience': audience, 'client': self.service.clients.current.get(),
                      'principal': BROWSER.get()['principal'], 'authenticated': BROWSER.get()['valid'],
                      'created': time.monotonic(), 'status': 'pending', 'suggestion': None,
                      'expiresAt': time.time() * 1000 + TTL * 1000,
                      'sourceKey': None, 'configRevision': None, 'usage': None, 'cost': None,
                      'retention': None, 'reused': False, 'generationId': None}
            record['_expiresAt'] = record['expiresAt']
            record['_restoreRequest'] = restore
            # A missing transient receipt never proves an old request was not
            # dispatched. Resolve its durable identity before readiness checks.
            record['_cacheOnly'] = not restore and self._claimed(key)
            config, provider, revision = self.settings()
            record['configRevision'] = revision
            if self.closed or self.service.closed:
                self._finish(record, 'cancelled')
            elif not self.enabled() or not config['enabled']:
                self._finish(record, 'disabled')
            elif not provider or not config['model']:
                self._finish(record, 'missing_selection')
            else:
                session = self.service._session(sid, hydrate=False)
                from .session_navigation import is_top_level
                if not is_top_level(session) or session.get('scheduledRunId'):
                    self._finish(record, 'unsupported', reason='conversation_ineligible')
                elif not eligible(self.service, session):
                    self._defer(record, 'conversation_unavailable')
                elif session.get('archived') or session.get('_deleting'):
                    self._finish(record, 'stale')
                elif session.get('status') not in {'idle', 'ready'}:
                    self._defer(record, 'conversation_busy')
                elif (not restore and len(self.jobs) >= 2) or any(
                        row['principal'] == record['principal'] and row['sessionId'] == sid
                        and row.get('task') and not row['task'].done() for row in self.records.values()):
                    self._finish(record, 'busy')
                else:
                    try:
                        config = dict(config)
                        if provider.get('sharedCatalogKey'):
                            config['_inputBudget'] = input_budget(self.manager, provider, config['model'],
                                                                   config.get('prompt', INSTRUCTION))
                            config['_catalogBudget'] = True
                        config.setdefault('_inputBudget', transcript_budget(config.get('prompt', INSTRUCTION)))
                        record['_captureConfig'] = config
                        record['epoch'] = self._epoch()
                        components, evidence = {}, {}
                        if restore:
                            rows, tail, record['sourceKey'] = snapshot(
                                self.service, sid, config, components=components, evidence=evidence)
                            if tail != args['expectedLastMessageId']:
                                raise Unavailable('source_changed')
                        else:
                            record['sourceKey'] = witness(self.service, sid, config, components=components,
                                                          evidence=evidence)
                        record['_sourceComponents'] = components
                        record['_fallbackKey'] = evidence.get('fallbackKey')
                    except (ValueError, OSError) as exc:
                        self._source_failure(record, exc)
            if restore:
                if record['status'] == 'pending':
                    try:
                        if self._cached(record, rows, restore=True):
                            self._retire(reserve=True)
                            record['_restoreBinding'] = True
                            record['expiry'] = asyncio.get_running_loop().call_later(TTL, self._expire, record)
                            if record['status'] == 'ready':
                                self._ready(record)
                            self.records[key] = record
                            return self.wire(record)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        self._source_failure(record, exc)
                    else:
                        self._finish(record, 'empty', reason='restore_no_match')
                return self.wire(record)
            record['expiry'] = asyncio.get_running_loop().call_later(TTL, self._expire, record)
            self._retire(reserve=True)
            if record['status'] == 'pending':
                # Exact request tombstone precedes capture and every effect.
                # Its domain-separated provisional source is replaced only
                # after a bounded canonical input has passed fresh admission.
                record['identity'] = key
                if not record['_cacheOnly']:
                    self.service.db.execute('INSERT INTO suggestion_requests VALUES (?,?)',
                                            (key, digest(['suggestion-request-v1', key])))
                    self.service.db.commit()
                task = asyncio.create_task(self.run(record, config))
                record['task'] = task
                self.jobs.add(task)
                task.add_done_callback(self._done)
            self.records[key] = record
            return self.wire(record)

    def _done(self, task):
        self.jobs.discard(task)
        if not task.cancelled():
            task.exception()

    async def complete(self, record, config, transcript):
        return await self.manager.probe('suggestion.complete', {
            'id': config['provider'], 'model': config['model'],
            'transcript': '\n\n'.join(format_message(row['role'], row['text']) for row in transcript),
            'effort': config.get('effort'),
            **({'prompt': config['prompt']} if 'prompt' in config else {}),
            # Revalidate after subprocess creation, immediately before writing
            # its private request pipe; a changed source never reaches transport.
            '_admit': lambda: self.current(record) and record['status'] == 'pending'},
            str(self.service.data_dir))

    async def run(self, record, config):
        provider_started = False
        try:
            async with asyncio.timeout(DEADLINE):
                rows, source_key = await capture(self.service, record['sessionId'], config,
                                                 record['expectedLastMessageId'])
                async with self.service.lock:
                    if (source_key != record['sourceKey'] or not self.current(record)
                            or record['status'] != 'pending'):
                        if record['status'] == 'pending':
                            self._finish(record, 'stale')
                        return
                    if self._cached(record, rows):
                        return
                    if not rows:
                        self._finish(record, 'empty', reason='no_usable_exchange')
                        return
                    # Paid identity is the exact bounded utility input, not the
                    # current resident/native/cold storage representation or a
                    # disposable reader fence. Rows are detached capture output.
                    source = digest(['suggestion-input-v1', record['principal'],
                                     record['sessionId'], record['configRevision'], rows])
                    record['_inputSource'] = source
                    record['_cacheKey'] = self._cache_key(record, config, rows)
                    if record['_cacheOnly']:
                        self._finish(record, 'expired', reason='prior_attempt_unavailable')
                        return
                    stable_source = record['_paidKey']
                    if self.service.db.execute('SELECT 1 FROM suggestion_requests WHERE source IN (?,?)',
                                               (source, stable_source)).fetchone():
                        # A demonstrable old-domain match can safely acquire
                        # its stable alias without changing that original claim.
                        with self.service.db:
                            self.service.db.execute('INSERT OR IGNORE INTO suggestion_requests VALUES (?,?)',
                                (digest(['suggestion-automatic-anchor-v1', stable_source]), stable_source))
                        self._finish(record, 'duplicate_source', reason=self._absence(record, source))
                        return
                    if not self._migration_allows(record, rows):
                        self._finish(record, 'duplicate_source', reason='migration_prior_attempt_unavailable')
                        return
                    # Preserve the original paid domain and every old claim;
                    # an additional stable identity prevents a discovery-process
                    # salt from buying another call after future cache eviction.
                    with self.service.db:
                        self.service.db.execute('INSERT OR IGNORE INTO suggestion_requests VALUES (?,?)',
                                                (digest(['suggestion-automatic-anchor-v1', stable_source]), stable_source))
                        self.service.db.execute('UPDATE suggestion_requests SET source=? WHERE identity=?',
                                                (source, record['identity']))
                    record['generationId'] = uuid.uuid4().hex
                    record['dispatchState'] = 'claimed'
                provider_started = True
                result = await self.complete(record, config, rows)
                if record['status'] == 'pending':
                    if self.current(record):
                        if result.get('status') in {'ready', 'empty'}:
                            # Durable commit precedes READY/EMPTY publication.
                            # Failure leaves the once-only paid claim intact.
                            result = self._save_success(record, result)
                        record.update({key: result.get(key) for key in ('status', 'suggestion', 'usage', 'cost')})
                        reason = (record.get('_currentFailure') if record['status'] == 'stale'
                                  and record.get('_currentFailure') in CURRENT_REASONS else result.get('reason'))
                        record['reason'] = reason if isinstance(reason, str) and reason in PROVIDER_REASONS else None
                        if record['status'] == 'ready':
                            self._ready(record)
                        self._diagnose(record)
                    else:
                        self._finish(record, 'stale')
        except asyncio.CancelledError:
            if record['status'] == 'pending':
                self._finish(record, 'cancelled')
        except TimeoutError:
            if record['status'] == 'pending':
                self._finish(record, 'timeout')
        except Unavailable as exc:
            if record['status'] == 'pending':
                reason = 'capture_source_changed' if str(exc) == 'source_changed' else str(exc)
                if not provider_started and reason in DEFERRED_REASONS:
                    self._defer(record, reason)
                else:
                    self._finish(record, 'stale' if str(exc) == 'source_changed' else 'unsupported',
                                 reason=reason if reason in PROVIDER_REASONS | READINESS_REASONS else None)
        except Exception as exc:
            if record['status'] == 'pending':
                # Do not retain exception strings: SDK errors may quote bodies,
                # credentials, endpoint URLs or other private response content.
                if provider_started:
                    record.update(failure(exc, 'construction'))
                    if record.get('_currentFailure') in CURRENT_REASONS:
                        record['reason'] = record['_currentFailure']
                    self._diagnose(record)
                else:
                    self._finish(record, 'failed')

    def invalidate(self, *, clear_cache=True):
        if clear_cache:
            self.service.db.execute('DELETE FROM suggestion_success_cache')
            self.service.db.commit()
        for record in self.records.values():
            self._finish(record, 'stale', reason=record.get('_currentFailure') or 'current_invalidated')
            if record.get('task') and not record['task'].cancelling():
                record['task'].cancel()

    async def close(self):
        self.closed = True
        self.invalidate(clear_cache=False)
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        for record in self.records.values():
            record['expiry'].cancel()
        self.records.clear()
        if self._manager is not None:
            await self._manager.close()
