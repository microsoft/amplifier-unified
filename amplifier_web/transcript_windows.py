"""Host-owned disposable message windows, separate from authoritative messages."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
import hashlib
import json

from .transcript_window import TranscriptWindowReader, RAW_LIMIT

MAX_PAGES = 32
MAX_BYTES = 32 * 1024 * 1024
# Opening a chat should not render an entire explicit history page. Older rows
# keep the same cursor/read owner and its independently requested page limit.
INITIAL_MESSAGES = 20


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _source(session):
    return {key: session.get(key) for key in
            ('id', 'nativeProject', 'nativeIdentity', 'runtimeSessionId', 'createdAt')}


def _visible(value):
    from .native_message_projection import _public_row, text_content
    return _public_row(value) and bool(text_content(value))


def _native_page(reader, source, before, limit, *, public_only=False, utility=False):
    from collections import Counter
    from .automatic_history import directory
    from .native_message_projection import message_time, native_input_id, text_content
    counts = Counter()
    def visible(value):
        exact_input = native_input_id(value)
        if exact_input:
            counts[exact_input] += 1
        # Even a hidden/media-only user input can establish what a later
        # assistant was answering. Its body is never projected into the utility.
        return (utility and value.get('role') == 'user') or _visible(value)

    result = reader.read_window(directory(source), {
        'project': source['nativeProject'],
        'nativeId': source.get('nativeIdentity') or source.get('runtimeSessionId') or source['id']},
        before=before, limit=limit, visible=visible, utility=utility)
    if result['status'] != 'ready':
        raise ValueError('Saved message window is unavailable: ' + result['reason'])
    window = result['messageWindow']
    # Only an initial, gap-free read of the entire primary proves marker
    # multiplicity for this display join. Count every validated raw occurrence,
    # including hidden/media-only inputs, without expanding the reader's budget.
    complete = (before is None and result['coverage']['rangeStart'] == 0
                and not window['hasEarlier'] and not result['unavailableRanges']
                and window['source'] == 'primary' and window['recoveredBackup'] is False)
    items = []
    for item in result['rows']:
        value = item['value']
        at = message_time(value)
        utility_fields = {}
        if public_only:
            from .native_message_projection import _public_blocks
            from .voice_input_projection import public_input
            from .chat_helpers import public_text, speaker
            metadata = value.get('metadata') or {}
            provenance = metadata.get('amplifier_input') or {}
            visible_text = public_text(value)
            text = (text_content({'content': _public_blocks(value, text_only=True)['blocks']})
                    if visible_text else '')
            voice = public_input(text, provenance)
            if voice:
                text = voice['text']
            utility_fields['inputActor'] = speaker(value)
            if utility and value['role'] == 'assistant' and isinstance(value.get('inputId'), str):
                utility_fields['inputId'] = value['inputId']
            if not text and not (utility and value['role'] == 'user'):
                continue
            if not visible_text:
                utility_fields['_nonpublicInput'] = True
        else:
            text = text_content(value)
        exact_input = native_input_id(value)
        items.append({'id': item['displayId'], 'role': value['role'],
            **utility_fields,
            **({'nativeInputId': exact_input} if exact_input else {}),
            'text': text, 'source': 'native', 'via': 'chat',
            'createdAt': at or source.get('createdAt', 0), 'timestampKnown': at is not None,
            'displayOnly': True, 'windowKey': window['windowKey'],
            'sourceReference': {'kind': 'transcript-window', 'byteOffset': item['byteOffset'],
                                'revision': window['revision'], 'restoreCursor': window['restoreCursor']}})
    for row in items:
        if row.get('nativeInputId') and (not complete or counts[row['nativeInputId']] != 1):
            row['nativeInputAmbiguous'] = True
    return {'items': items, **window, 'coverage': {'kind': 'native-saved', **result['coverage']},
            'unavailableRanges': result['unavailableRanges'], '_owner': source}


class TranscriptWindows:
    def __init__(self, service):
        self.service = service
        self.reader = TranscriptWindowReader()
        self.pages = OrderedDict()
        self.initial = OrderedDict()
        self.bytes = 0
        self.jobs = set()
        self.closed = False
        self._epoch = 0
        self._fences = OrderedDict()
        from .peer_originals import PeerOriginals
        self.peer_originals = PeerOriginals()
        self._peer_resident = OrderedDict()
        self._peer_failed = set()

    def peer_save_failed(self, identities):
        entries = getattr(getattr(self.service, '_message_preparation', None), 'entries', {})
        for identity in identities:
            if self.initial.get(identity, {}).get('inlinePeerPage'):
                self.initial.pop(identity, None)
        self._peer_failed.intersection_update(entries)
        self._peer_failed.update(set(identities).intersection(entries))

    def peer_save_committed(self, identities):
        self._peer_failed.difference_update(identities)

    def _database_epoch(self):
        db = self.service.db
        if db.in_transaction:
            return None  # A rollback is not a reusable index witness.
        return (id(db), db.execute('PRAGMA main.data_version').fetchone()[0], db.total_changes)

    @staticmethod
    def _peer_wanted(rows):
        from .peer_attribution import input_identity
        return [row for row in rows if isinstance(row, dict) and row.get('role') == 'user'
                and row.get('source') != 'native' and input_identity(row)
                and (row.get('via') == 'peer' or row.get('inputOrigin') == 'peer')]

    def _committed_messages(self, session):
        entries = getattr(getattr(self.service, '_message_preparation', None), 'entries', {})
        entry = entries.get(session['id'])
        return entry if (entry and entry.owner == id(session)
                         and session['id'] not in self._peer_failed) else None

    def _resident_proof(self, rows, wanted, revision=None):
        if not wanted:
            return None
        from .peer_originals import requested_identities
        key = (revision, requested_identities(wanted)) if revision is not None else None
        if key in self._peer_resident:
            self._peer_resident.move_to_end(key)
            return self._peer_resident[key][0]
        try:
            proof = self.peer_originals.resident(rows, wanted)
        except ValueError:
            if key is None:
                raise
            # A deterministic refusal for immutable committed bytes is reusable
            # too. Do not rescan the same malformed prefix on each scalar tick.
            proof = None
        if key is not None:
            # Only canonical committed, detached snapshots supply revision.
            # Mutable resident callers always do a fresh explicit-read scan.
            size = len(json.dumps(proof.originals, ensure_ascii=False).encode()) if proof else 0
            self._peer_resident[key] = (proof, size)
            while self._peer_resident and (len(self._peer_resident) > 16
                    or sum(value[1] for value in self._peer_resident.values()) > 8 * 1024 * 1024):
                self._peer_resident.popitem(last=False)
        return proof

    def exact_peer_original(self, session, message_id, input_id):
        """Explicit preview guard: fresh current originals, never a display cache."""
        wanted = [{'id': message_id, 'inputId': input_id}]
        cold = self._cold_source(session)
        if cold is None:
            return self.peer_originals.resident(dict.get(session, 'messages', ()), wanted)
        source, fence = _source(session), self._fence(session['id'])
        proof = self.peer_originals.cold(cold, wanted)
        current = self.service._session(session['id'], hydrate=False)
        if (_source(current) != source or self._fence(session['id']) != fence
                or self._cold_source(current) != cold):
            raise ValueError('The original source changed.')
        return proof

    def _fence(self, identity):
        value = self._fences.pop(identity, None)
        if value is None:
            self._epoch += 1
            value = self._epoch
        self._fences[identity] = value
        while len(self._fences) > 64:
            self._fences.popitem(last=False)
        return value

    def invalidate(self, session_ids=None):
        for identity in tuple(self._fences):
            if session_ids is None or identity in session_ids:
                self._epoch += 1
                self._fences[identity] = self._epoch

    def _read_finished(self, task):
        self.jobs.discard(task)
        if not task.cancelled():
            task.exception()  # A cancelled HTTP waiter must not orphan failures.

    async def _read_job(self, work):
        # Admission and registration have no intervening await. One job owns
        # window read, peer qualification and detachment until physical return.
        if self.closed:
            raise ValueError('Saved message readers are closed.')
        if len(self.jobs) >= 8:
            raise ValueError('Saved message readers are busy. Try again.')
        task = asyncio.create_task(asyncio.to_thread(work))
        self.jobs.add(task)
        task.add_done_callback(self._read_finished)
        return await asyncio.shield(task)

    async def close(self):
        self.closed = True
        # File reads have fixed byte/object bounds. Cancellation of an HTTP
        # waiter never releases ownership while its physical read still runs.
        if self.jobs:
            await asyncio.gather(*tuple(self.jobs), return_exceptions=True)
        self.pages.clear()
        self.initial.clear()
        self._peer_resident.clear()
        self._peer_failed.clear()
        self.peer_originals.cache.clear()
        self.peer_originals.retained_bytes = 0
        self.bytes = 0

    def bound_web(self):
        clients = getattr(self.service, 'clients', None)
        identity = clients.current.get() if clients else None
        return bool(identity and clients.records.get(identity, {}).get('kind') == 'web')

    def observed(self, session_id):
        service = self.service
        for queue, identity in getattr(service, 'queue_clients', {}).items():
            record = service.clients.records.get(identity, {})
            if (service.queue_sessions.get(queue) is None and record.get('kind') == 'web'
                    and record.get('selectedSessionId') == session_id):
                return True
        return False

    def _notify(self, session_id):
        service = self.service
        projections = getattr(service, 'projections', None)
        if projections:
            projections.detail_bodies.pop(session_id, None)
        clients = getattr(service, 'clients', None)
        if not clients:
            return
        identities = set(getattr(service, 'queue_clients', {}).values())
        identities.add(clients.current.get())
        for identity in identities:
            record = clients.records.get(identity, {})
            if record.get('kind') == 'web' and record.get('selectedSessionId') == session_id:
                service.shell.notify(identity)

    def _retain(self, session_id, page, encoded_size):
        if encoded_size > MAX_BYTES:
            raise ValueError('Saved message window exceeds the display budget.')
        key = (session_id, page['windowKey'])
        old = self.pages.pop(key, None)
        if old:
            self.bytes -= old[1]
        self.pages[key] = (page, encoded_size)
        self.bytes += encoded_size
        while len(self.pages) > MAX_PAGES or self.bytes > MAX_BYTES:
            removed_key, (_, size) = self.pages.popitem(last=False)
            self.bytes -= size
            entry = self.initial.get(removed_key[0])
            if entry and entry.get('key') == removed_key:
                entry.update(key=None, status='unavailable', error='This message window was retired. Select the chat again to reload it.')
                self._notify(removed_key[0])
        return key

    def _cold_source(self, session):
        reference = dict.get(session, '_coldFields', {}).get('messages')
        if reference and not dict.__contains__(session, 'messages'):
            from . import message_store
            if message_store.is_sqlite_reference(reference):
                return message_store.detach(self.service.db, reference)
            from .resource_files import detach
            return detach(self.service.db, reference['$resource'])
        return None

    def _cold_identity(self, session):
        reference = dict.get(session, '_coldFields', {}).get('messages')
        if not isinstance(reference, dict):
            return None
        from . import message_store
        if message_store.is_sqlite_reference(reference):
            try:
                return message_store.reference_identity(self.service.db, reference)
            except ValueError:
                return None
        return reference.get('$resource')

    def _saved_stamp(self, session):
        rows = session.get('messages', [])
        return [session['id'], self._fence(session['id']), len(rows), rows[0].get('id') if rows else None,
                rows[-1].get('id') if rows else None, session.get('nativeRevision')]

    def exact_saved_originals(self, session):
        """Fresh complete bounded originals for a synchronous receipt guard.

        Called under writer exclusion. Reuse the canonical immutable-resource
        reader and its byte/object/file fences; never hydrate a ColdRecord or
        treat a prior display-page cache as current authority. Partial sets
        cannot establish global uniqueness, even if they contain the wanted ID.
        """
        cold = self._cold_source(session)
        if cold is None:
            return dict.get(session, 'messages', ())
        from . import message_store
        identity, source, fence = session['id'], _source(session), self._fence(session['id'])
        if isinstance(cold, message_store.SqliteMessageSource):
            page = message_store.read_detached_window(cold, self.reader, session_id=identity, fence=fence, limit=100)
        else:
            from .saved_message_window import read_saved_window
            page = read_saved_window(cold, self.reader, session_id=identity, fence=fence, limit=100)
        current = self.service._session(identity, hydrate=False)
        if (_source(current) != source or self._fence(identity) != fence
                or self._cold_source(current) != cold or page['hasEarlier'] or page['unavailableRanges']):
            raise ValueError('The complete original source is unavailable or changed.')
        return page['items']

    def _saved_page(self, session, before, limit, *, committed=None):
        stamp = self._saved_stamp(session)
        if committed is not None:
            stamp = [session['id'], committed.prepared.identity]
        source = _digest(stamp)
        rows = committed.snapshot if committed is not None else session.get('messages', [])
        end = len(rows)
        if before is not None:
            try:
                cursor = self.reader._parse(before)
            except Exception:
                raise ValueError('The saved message cursor is no longer valid.') from None
            if (cursor.get('kind') != 'saved-web' or cursor.get('source') != source
                    or cursor.get('sessionId') != session['id']
                    or type(cursor.get('end')) is not int or not 0 <= cursor['end'] <= end):
                raise ValueError('The saved messages changed. Refresh before paging.')
            end = cursor['end']
        from .saved_message_window import resident_rows
        selected, gaps, start = resident_rows(rows, end, limit)
        token = self.reader._token({'kind': 'saved-web', 'source': source,
            'sessionId': session['id'], 'end': start}) if start else None
        return {'items': selected, 'mode': 'cursor', 'before': token,
                'hasEarlier': bool(start), 'total': None, 'offset': None, 'scope': 'recent',
                'revision': source, 'windowKey': _digest([source, start, end]),
                'coverage': {'kind': 'saved-web', 'historyComplete': False}, 'unavailableRanges': gaps,
                '_savedComplete': start == 0 and end == len(rows) and not gaps,
                **({'_committedRevision': committed.prepared.identity,
                    'coverage': {'kind': 'saved-web', 'historyComplete': False,
                        'provenance': {'basis': 'committed-snapshot',
                            'revision': committed.prepared.identity,
                            'countsScope': 'requested-originals-global',
                            'liveHistoryChecked': False}}} if committed is not None else {})}

    def public_native_tail(self, session):
        """Reuse a bounded utility page while its physical source is unchanged.

        Generic save/event fences retire presentation caches, not public text.
        A changed file stamp requires the same bounded canonical reader again;
        neither a cached body nor an old stat becomes current authority.
        """
        from .automatic_history import directory
        source = _source(session)
        revision = self.reader.source_revision(directory(source), {
            'project': source['nativeProject'],
            'nativeId': source.get('nativeIdentity') or source.get('runtimeSessionId') or source['id']})
        for page, _ in reversed(self.pages.values()):
            if (page.get('_publicUtility') and page.get('_owner') == source
                    and page.get('revision') == revision):
                return page
        page = _native_page(self.reader, source, None, RAW_LIMIT, public_only=True, utility=True)
        if page['revision'] != revision:
            raise ValueError('The public transcript source changed during reading.')
        page.update(_publicUtility=True)
        page['windowKey'] = _digest([page['windowKey'], 'public-utility'])
        size = len(json.dumps(page, ensure_ascii=False, separators=(',', ':')).encode())
        self._retain(session['id'], page, size)
        return page

    def public_saved_tail(self, session, cold):
        """Bounded saved suffix for utility freshness, never cold hydration.

        Reuse the existing page cache only for the exact resource/index, owner
        and fresh physical signature. A change re-enters the canonical bounded
        reader; physical storage identity is not the utility's public input.
        """
        from . import message_store
        source = _source(session)
        if isinstance(cold, message_store.SqliteMessageSource):
            signature = list(message_store.detached_signature(cold))
            binding = {'source': source, 'resource': cold.identity, 'signature': signature}
            for page, _ in reversed(self.pages.values()):
                if page.get('_savedUtilityBinding') == binding:
                    return page, signature
            page = message_store.read_detached_window(
                cold, self.reader, session_id=session['id'], fence=0,
                limit=RAW_LIMIT, contiguous=True,
            )
            if list(message_store.detached_signature(cold)) != signature:
                raise ValueError('The public saved source changed during reading.')
            page['_savedUtilityBinding'] = binding
            page['windowKey'] = _digest([page['windowKey'], 'public-utility'])
            size = len(json.dumps(page, ensure_ascii=False, separators=(',', ':')).encode())
            self._retain(session['id'], page, size)
            return page, signature
        from .resource_files import detached_signature
        from .saved_message_window import read_saved_window
        signature = list(detached_signature(cold))
        binding = {'source': source, 'resource': cold.identity,
                   'directory': str(cold.directory), 'index': cold.indexed, 'signature': signature}
        for page, _ in reversed(self.pages.values()):
            if page.get('_savedUtilityBinding') == binding:
                return page, signature
        page = read_saved_window(cold, self.reader, session_id=session['id'], fence=0,
                                 limit=RAW_LIMIT, contiguous=True)
        if list(detached_signature(cold)) != signature:
            raise ValueError('The public saved source changed during reading.')
        page['_savedUtilityBinding'] = binding
        page['windowKey'] = _digest([page['windowKey'], 'public-utility'])
        size = len(json.dumps(page, ensure_ascii=False, separators=(',', ':')).encode())
        self._retain(session['id'], page, size)
        return page, signature

    async def read(self, session_id, *, before=None, limit=100, native=False, public_only=False):
        if self.closed:
            raise ValueError('Saved message readers are closed.')
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Choose 1 to 100 messages.')
        async with self.service.lock:
            if self.closed:
                raise ValueError('Saved message readers are closed.')
            session = self.service._session(session_id, hydrate=False)
            source = _source(session)
            fence = self._fence(session_id)
            use_native = native or session.get('historyManaged') is True
            cold = self._cold_source(session) if not use_native else None
            committed = None
            if not use_native and cold is None:
                if before is not None:
                    cursor = self.reader._parse(before)
                    entry = self._committed_messages(session)
                    if entry is not None and cursor.get('source') == _digest([session_id, entry.prepared.identity]):
                        committed = entry
                # Canonical saved IDs, attachments and action authority survive.
                page = self._saved_page(session, before, limit, committed=committed)
        def read_and_prepare():
            if use_native:
                result = _native_page(self.reader, source, before, limit,
                                      **({'public_only': True} if public_only else {}))
            elif cold is not None:
                from . import message_store
                if isinstance(cold, message_store.SqliteMessageSource):
                    result = message_store.read_detached_window(
                        cold, self.reader, session_id=session_id,
                        fence=fence, before=before, limit=limit,
                    )
                else:
                    from .saved_message_window import read_saved_window
                    result = read_saved_window(cold, self.reader, session_id=session_id,
                                               fence=fence, before=before, limit=limit)
            else:
                result = page
            if not use_native:
                if cold is not None:
                    result['_savedComplete'] = before is None and not result['hasEarlier'] and not result['unavailableRanges']
                result['_savedOwner'] = {'source': source, 'fence': fence,
                                        'resource': cold.identity if cold is not None else None}
            if public_only:
                # The sanitized utility view must never replace an ordinary page
                # under its display cache identity or become an initial chat window.
                result['windowKey'] = _digest([result['windowKey'], 'public-utility'])
                result['_publicUtility'] = True
                result['_utilityTail'] = before is None and limit == 100
            proof = None
            wanted = self._peer_wanted(result['items']) if not use_native and not public_only else []
            if wanted and cold is not None:
                # This second phase stays in the SAME admitted physical job:
                # cancellation/shutdown never loses it or admits a ninth worker.
                try:
                    proof = self.peer_originals.cold(cold, wanted)
                except (ValueError, OSError):
                    pass
            detached = copy.deepcopy(result)
            size = len(json.dumps(detached, ensure_ascii=False, separators=(',', ':')).encode())
            return detached, size, proof, wanted
        page, size, proof, wanted = await self._read_job(read_and_prepare)
        if size > MAX_BYTES:
            raise ValueError('Saved message window exceeds the display budget.')
        async with self.service.lock:
            if self.closed:
                raise ValueError('Saved message readers are closed.')
            current = self.service._session(session_id, hydrate=False)
            database_epoch = self._database_epoch() if cold is not None else None
            if (_source(current) != source or not public_only and self._fence(session_id) != fence
                    or cold is not None and self._cold_source(current) != cold
                    or committed is not None and self._committed_messages(current) is not committed):
                raise ValueError('The selected message source changed.')
            if wanted and cold is None:
                try:
                    proof = self._resident_proof(
                        committed.snapshot if committed is not None else dict.get(current, 'messages', ()),
                        wanted, (session_id, committed.prepared.identity) if committed is not None else None)
                except (ValueError, OSError):
                    proof = None
            page['_peerChecked'] = bool(wanted)
            if proof is not None:
                page['_peerProof'] = proof
                # Do not retain Detached.indexed: legacy inline resources can
                # contain the entire history. Proof retains compact witnesses.
                page['_peerSource'] = cold.identity if cold is not None else None
                if cold is not None and proof.revision[1][0] == 'inline':
                    # Validate bytes at this explicit read; passive projections
                    # only reuse when no DB write could have changed the index.
                    # The exact index was just recaptured and compared to the
                    # validated source under this exclusion. An unrelated write
                    # during the worker need not suppress that fresh equality.
                    # External writes racing this final recapture still fence it.
                    page['_peerIndexEpoch'] = (database_epoch if database_epoch is not None
                        and database_epoch == self._database_epoch() else None)
                size += len(json.dumps(proof.originals, ensure_ascii=False).encode())
            self._retain(session_id, page, size)
        if public_only:
            # Utility callers own their own input-acceptance projection. Browser
            # wire decoration adds native progress even to accepted ACP inputs.
            return {key: copy.deepcopy(value) for key, value in page.items() if not key.startswith('_')}
        return self._wire(page, session_id)

    def _wire(self, page, session_id):
        result = {key: copy.deepcopy(value) for key, value in page.items()
                  if key not in {'items', '_peerProof', '_peerSource', '_peerChecked',
                                 '_peerIndexEpoch', '_committedRevision'}}
        from .peer_attribution import derive
        # Attribution requires global duplicate checks. Only a complete bounded
        # saved set supplies that proof; neither a native suffix nor a partial
        # saved page may promote a single local match into global uniqueness.
        complete = result.pop('_savedComplete', False) is True
        resolver = getattr(self.service.projections, 'resolver', None)
        proof = page.get('_peerProof')
        if proof is not None and page.get('_peerSource') is not None:
            from .resource_files import detached_signature
            from .media_saved_aliases import _indexed_evidence
            current = self.service._session(session_id, hydrate=False, allow_deleting=True)
            try:
                reference = self._cold_identity(current)
                if dict.__contains__(current, 'messages') or reference != page['_peerSource']:
                    proof = None
                elif proof.revision[1][0] == 'inline':
                    if page.get('_peerIndexEpoch') is None or page['_peerIndexEpoch'] != self._database_epoch():
                        proof = None
                elif proof.revision[1][0] == 'sqlite':
                    from . import message_store
                    cold = self._cold_source(current)
                    if (not isinstance(cold, message_store.SqliteMessageSource)
                            or cold.identity != page['_peerSource']
                            or cold.signature != proof.revision[1]):
                        proof = None
                else:
                    cold = self._cold_source(current)
                    if (cold is None or cold.identity != page['_peerSource']
                        or (str(cold.directory) if cold.directory is not None else None,
                            cold.identity, *_indexed_evidence(cold.indexed)) != proof.revision[0]
                        or detached_signature(cold) != proof.revision[1]):
                        proof = None
            except (ValueError, OSError):
                proof = None
        # Never expose a committed snapshot's nested dictionaries to a reader.
        selected = copy.deepcopy(page['items'])
        owner = {'id': session_id, 'messages': selected}
        if proof is not None and resolver is not None:
            rows = resolver(owner, selected, proof=proof)
        else:
            rows = derive(owner, selected,
                          resolver if complete and not page.get('_peerChecked') else None)
        result['items'] = rows
        result.pop('_owner', None)
        result.pop('_savedOwner', None)
        # Reactions belong to the canonical saved message ID, independently of
        # the disposable body window. Look up only admitted IDs and never copy
        # unsupported annotation fields or decorate native display-only rows.
        current = self.service._session(session_id, hydrate=False, allow_deleting=True)
        annotations = dict.get(current, 'messageAnnotations', {})
        from .input_status import annotate as input_annotation
        for index, row in enumerate(result['items']):
            row = input_annotation(current, row)
            result['items'][index] = row
            if not row.get('displayOnly'):
                from .browser_detail import compact
                result['items'][index] = compact(row, session_id, 'messages')
                annotation = annotations.get(row.get('id'), {})
                if isinstance(annotation, dict):
                    for field in ('reactions', 'assistantReactions'):
                        if field in annotation:
                            result['items'][index][field] = copy.deepcopy(annotation[field])
                if row.get('attribution'):
                    result['items'][index]['attribution'] = row['attribution']
        return result

    async def load(self, session_id, *, only_if_changed=False):
        if self.closed:
            return
        from .errors import AppError
        try:
            await self._load(session_id, only_if_changed=only_if_changed)
        except asyncio.CancelledError:
            self.initial.pop(session_id, None)
            raise
        except AppError as exc:
            if exc.status in {404, 409}:
                self.initial.pop(session_id, None)
                return
            raise
        except (ValueError, OSError):
            async with self.service.lock:
                if self.closed:
                    return
                try:
                    session = self.service._session(session_id, hydrate=False)
                except AppError as exc:
                    if exc.status in {404, 409}:
                        self.initial.pop(session_id, None)
                        return
                    raise
                reference = self._cold_identity(session)
                self.initial[session_id] = {'status': 'unavailable', 'source': _source(session),
                    'savedSource': [reference, self._fence(session_id)],
                    'error': 'Could not read this saved message window. Original files are unchanged.'}
            while len(self.initial) > MAX_PAGES:
                self.initial.popitem(last=False)
            self._notify(session_id)

    @staticmethod
    def _continuation_status(stamp, previous_native):
        return (
            'current' if stamp is not None and stamp == previous_native
            else 'available' if stamp is not None
            else 'unknown'
        )

    def _is_legacy_peer_page(self, session, *, managed, has_cold):
        if managed or has_cold:
            return False
        inline = dict.get(session, 'messages', ())
        return bool(
            INITIAL_MESSAGES < len(inline) <= 100
            and self._committed_messages(session) is None
            and self._peer_wanted(inline[-INITIAL_MESSAGES:])
        )

    def _inline_entry_current(self, entry, session, *, source, stamp, previous_native, managed, has_cold):
        if not entry or entry.get('status') != 'ready':
            return False
        if entry.get('source') != source or entry.get('stamp') != stamp:
            return False
        if managed:
            return entry.get('key') in self.pages
        if has_cold or self._is_legacy_peer_page(session, managed=False, has_cold=False):
            return False
        continuation = {'status': self._continuation_status(stamp, previous_native)}
        return (
            entry.get('key') is None
            and not entry.get('inlinePeerPage')
            and entry.get('continuation') == continuation
        )

    async def is_current_for_refresh(self, session):
        """Fast lock-free check used by background catalog polls before acquiring load/service locks.

        Cold-resource sessions are intentionally excluded so ``_load()`` always validates
        their indexed ``state_resources`` record via ``_cold_source()`` / ``detach()``.
        """
        if self.closed or not isinstance(session, dict):
            return False
        session_id = session.get('id')
        entry = self.initial.get(session_id)
        if not entry or entry.get('status') != 'ready':
            return False
        source = _source(session)
        managed = session.get('historyManaged') is True
        previous_native = session.get('nativeRevision')
        has_cold = bool(dict.get(session, '_coldFields', {}).get('messages')
                        and not dict.__contains__(session, 'messages'))
        if not managed and has_cold:
            return False
        if not self._inline_entry_current(
            entry, session, source=source, stamp=entry.get('stamp'),
            previous_native=previous_native, managed=managed, has_cold=has_cold,
        ):
            return False
        from .automatic_history import revision
        stamp = await asyncio.to_thread(revision, source) if source.get('nativeProject') else None
        if self.closed:
            return True
        # Re-verify that neither the entry nor the session's identity/cold state changed during the await.
        current_entry = self.initial.get(session_id)
        if current_entry is not entry:
            return False
        by_id = (self.service.projections.sessions(self.service.state).by_id
                 if hasattr(self.service, 'projections') else None)
        current_session = by_id.get(session_id) if by_id is not None else None
        if current_session is not session or _source(current_session) != source:
            return False
        cur_managed = current_session.get('historyManaged') is True
        cur_has_cold = bool(dict.get(current_session, '_coldFields', {}).get('messages')
                            and not dict.__contains__(current_session, 'messages'))
        if cur_managed != managed or cur_has_cold != has_cold:
            return False
        if not managed and current_session.get('nativeRevision') != previous_native:
            return False
        return self._inline_entry_current(
            current_entry, current_session, source=source, stamp=stamp,
            previous_native=previous_native, managed=cur_managed, has_cold=cur_has_cold,
        )

    async def _load(self, session_id, *, only_if_changed=False):
        # Existing AutomaticHistory per-session lock coalesces initial readers.
        from .automatic_history import revision
        async with self.service.lock:
            session = self.service._session(session_id, hydrate=False)
            source = _source(session)
            managed = session.get('historyManaged') is True
            previous_native = session.get('nativeRevision')
            cold = self._cold_source(session) if not managed else None
            legacy_peer_page = self._is_legacy_peer_page(session, managed=managed, has_cold=cold is not None)
            saved_source = [cold.identity if cold is not None else None, self._fence(session_id)]
        stamp = await asyncio.to_thread(revision, source) if source.get('nativeProject') else None
        if self.closed:
            return
        entry = self.initial.get(session_id)
        if (only_if_changed and entry and entry.get('stamp') == stamp
                and entry.get('source') == source and entry.get('status') == 'ready'
                and (managed or entry.get('savedSource') == saved_source)):
            return
        if not managed:
            continuation = {'status': self._continuation_status(stamp, previous_native)}
            if (only_if_changed and cold is None and not legacy_peer_page
                    and entry and entry.get('status') == 'ready'
                    and entry.get('stamp') == stamp and entry.get('source') == source
                    and entry.get('continuation') == continuation
                    and entry.get('key') is None and not entry.get('inlinePeerPage')):
                # Active inline web chat: fence bumps do not alter continuation status
                # or require evicting detail_bodies / firing shell.notify().
                entry['savedSource'] = saved_source
                return
            page = await self.read(session_id, limit=INITIAL_MESSAGES) if cold is not None or legacy_peer_page else None
            if self.closed:
                return
            self.initial[session_id] = {'status': 'ready', 'stamp': stamp,
                'source': source, 'savedSource': saved_source,
                'inlinePeerPage': bool(legacy_peer_page),
                **({'key': (session_id, page['windowKey'])} if page else {}),
                'continuation': continuation}
            while len(self.initial) > MAX_PAGES:
                self.initial.popitem(last=False)
            self._notify(session_id)
            return
        self.initial[session_id] = {'status': 'loading', 'stamp': stamp}
        self._notify(session_id)
        try:
            page = await self.read(session_id, limit=INITIAL_MESSAGES)
            if self.closed:
                return
            self.initial[session_id] = {'status': 'ready', 'stamp': stamp, 'source': source,
                                        'key': (session_id, page['windowKey'])}
        except asyncio.CancelledError:
            self.initial.pop(session_id, None)
            raise
        except (ValueError, OSError):
            if self.closed:
                return
            self.initial[session_id] = {'status': 'unavailable', 'stamp': stamp,
                'error': 'Could not read this saved message window. Original files are unchanged.'}
        while len(self.initial) > MAX_PAGES:
            self.initial.popitem(last=False)
        self._notify(session_id)

    def project(self, session):
        result = self._project(session)
        result.update(sharedHistoryOffset=None, sharedHistoryUserTurnOffset=None)
        result['messageWindow']['globalInputUniqueness'] = 'unknown'
        return result

    def _project(self, session):
        entry = self.initial.get(session['id'], {})
        if not session.get('historyManaged'):
            if dict.get(session, '_coldFields', {}).get('messages') and not dict.__contains__(session, 'messages'):
                reference = self._cold_identity(session)
                retained = self.pages.get(entry.get('key'))
                if retained is None or entry.get('savedSource') != [reference, self._fence(session['id'])]:
                    failed = (entry.get('status') == 'unavailable' and entry.get('savedSource') == [reference, self._fence(session['id'])])
                    return {'messages': [], 'messageWindow': {'mode': 'cursor', 'before': None,
                        'hasEarlier': False, 'total': None, 'offset': None},
                        'historyLoading': not failed, 'historyError': entry.get('error') if failed else None}
                page = self._wire(retained[0], session['id'])
            else:
                committed = self._committed_messages(session)
                raw_page = self._saved_page(session, None, INITIAL_MESSAGES)
                wanted = self._peer_wanted(raw_page['items'])
                if wanted and committed is None and entry.get('inlinePeerPage') and session['id'] not in self._peer_failed:
                    # A newly opened inline history can predate snapshot preparation.
                    # Reuse only its observed read page for passive display.
                    retained = self.pages.get(entry.get('key'))
                    if retained and retained[0]['windowKey'] == raw_page['windowKey']:
                        from .message_preparation import _same
                        if _same(raw_page['items'], retained[0]['items'], [100_000]):
                            raw_page = {**retained[0], 'coverage': {**raw_page['coverage'],
                                'provenance': {'basis': 'observed-page', 'liveHistoryChecked': False}}}
                if wanted and committed is not None:
                    raw_page['_peerChecked'] = True
                    try:
                        saved_page = self._saved_page(session, None, INITIAL_MESSAGES, committed=committed)
                        from .message_preparation import _same
                        # Visibility check only, not a live global-uniqueness
                        # witness. Return snapshot rows WITH snapshot counts.
                        # Unpublished off-page edits do not relabel that snapshot
                        # as current; explicit reads/actions always revalidate.
                        if (len(dict.get(session, 'messages', ())) == len(committed.snapshot)
                                and raw_page['unavailableRanges'] == saved_page['unavailableRanges']
                                and _same(raw_page['items'], saved_page['items'], [100_000])):
                            raw_page = saved_page
                            raw_page['_peerProof'] = self._resident_proof(
                                committed.snapshot, wanted,
                                (session['id'], committed.prepared.identity))
                        else:
                            raw_page['_peerChecked'] = True
                    except (ValueError, OSError):
                        pass
                page = self._wire(raw_page, session['id'])
            return {'messages': page.pop('items'), 'messageWindow': page,
                    'nativeContinuation': entry.get('continuation', {'status': 'unknown'}),
                    'historyLoading': False, 'historyError': None}
        if entry.get('source') is not None and entry.get('source') != _source(session):
            entry = {}
        retained = self.pages.get(entry.get('key'))
        if retained:
            page = self._wire(retained[0], session['id'])
            return {'messages': page.pop('items'), 'messageWindow': page,
                    'historyLoading': False, 'historyError': None}
        return {'messages': [], 'messageWindow': {'mode': 'cursor', 'before': None,
                'hasEarlier': False, 'total': None, 'offset': None, 'status': entry.get('status', 'loading')},
                'historyLoading': entry.get('status', 'loading') == 'loading', 'historyError': entry.get('error')}

    async def read_text(self, session_id, args):
        key = (session_id, args.get('windowKey'))
        retained = self.pages.get(key)
        if not retained or args.get('field') != 'text':
            raise ValueError('This message window expired. Reload its page.')
        async with self.service.lock:
            current = self.service._session(session_id, hydrate=False)
            source = _source(current)
        saved_owner = retained[0].get('_savedOwner')
        if saved_owner:
            async with self.service.lock:
                current = self.service._session(session_id, hydrate=False)
                cold = self._cold_source(current)
                if (saved_owner != {'source': _source(current), 'fence': self._fence(session_id),
                                    'resource': cold.identity if cold is not None else None}
                        or self.pages.get(key) is not retained):
                    raise ValueError('The saved message source changed.')
        else:
            if source != retained[0].get('_owner'):
                raise ValueError('The saved message owner changed.')
            from .automatic_history import directory
            owner = {'project': source['nativeProject'], 'nativeId': source.get('nativeIdentity') or source.get('runtimeSessionId') or source['id']}
            revision = await asyncio.to_thread(self.reader.source_revision, directory(source), owner)
            async with self.service.lock:
                current = self.service._session(session_id, hydrate=False)
                if (_source(current) != source or self.pages.get(key) is not retained
                        or revision != retained[0]['revision']):
                    raise ValueError('The saved message source changed.')
        row = next((row for row in retained[0]['items'] if row.get('id') == args.get('id')), None)
        if not row or (not saved_owner and not row.get('displayOnly')):
            raise ValueError('This message window no longer owns that text.')
        text = row['text']
        digest = hashlib.sha256(text.encode()).hexdigest()
        if args.get('digest') != digest:
            raise ValueError('This message text changed.')
        start, limit = args.get('offset', 0), args.get('limit', 16000)
        if isinstance(start, str) and start.isdecimal() and len(start) <= 10:
            start = int(start)
        if isinstance(limit, str) and limit.isdecimal() and len(limit) <= 6:
            limit = int(limit)
        if type(start) is not int or not 0 <= start <= len(text) or type(limit) is not int or not 1 <= limit <= 50000:
            raise ValueError('Choose a bounded text range.')
        end = min(len(text), start + limit)
        return {'value': text[start:end], 'nextOffset': end if end < len(text) else None,
                'total': len(text)}

    @staticmethod
    def _public_room_row(row):
        return (row.get('role') in {'user', 'assistant'} and not row.get('partial')
                and type(row.get('roomSequence')) is int and row['roomSequence'] > 0
                and isinstance(row.get('text'), str) and not row.get('displayOnly'))

    async def read_room(self, session_id, *, before=None, limit=20):
        """Public source data only, without browser actions or private drafts.

        Paging and text ownership remain with the existing saved-window owner.
        A page can contain fewer public rows than its physical source range.
        """
        from .shared_conversation import SharedConversations
        page = await self.read(session_id, before=before, limit=limit)
        retained = self.pages.get((session_id, page['windowKey']))
        if retained is None:
            raise ValueError('This message window expired. Reload its page.')
        items = []
        for row in retained[0]['items']:
            if not self._public_room_row(row):
                continue
            item = {key: copy.deepcopy(row[key]) for key in
                    ('id', 'roomSequence', 'role', 'agentId', 'agentLabel', 'createdAt') if key in row}
            actor, is_agent = SharedConversations._actor(row)
            item['author'] = {'id': actor, 'isAgent': is_agent}
            text = row['text']
            item.update(text=text[:2048], textTruncated=len(text) > 2048)
            if item['textTruncated']:
                item['continuation'] = {'message_id': row['id'], 'window_key': page['windowKey'],
                    'digest': hashlib.sha256(text.encode()).hexdigest(), 'offset': 2048}
            items.append(item)
        return {'conversationId': session_id, 'items': items, 'before': page['before'],
                'hasEarlier': page['hasEarlier'], 'unavailableRanges': page['unavailableRanges']}

    async def read_room_text(self, session_id, *, message_id, window_key, digest, offset=0, limit=8000):
        retained = self.pages.get((session_id, window_key))
        row = next((row for row in retained[0]['items'] if row.get('id') == message_id), None) if retained else None
        if row is None or not self._public_room_row(row):
            raise ValueError('This public message window expired. Reload its page.')
        result = await self.read_text(session_id, {'field': 'text', 'id': message_id,
            'windowKey': window_key, 'digest': digest, 'offset': offset, 'limit': limit})
        return {'conversationId': session_id, 'messageId': message_id, 'offset': offset, **result}
