"""Transcript-aware fork policy for the web host; no execution is replayed."""
from __future__ import annotations

import copy
import hashlib
from datetime import UTC, datetime
import json
from pathlib import Path

from .host.config import write_private
from .host.storage import SessionStore
from .native_message_projection import message_time, native_input_id as _input_identity, text_content


class _BoundaryUnavailable(ValueError):
    """No boundary evidence exists, rather than conflicting saved evidence."""


def context_digest(messages):
    """Bind an edit to all saved content, ignoring only context-owned sequence IDs."""
    digest = hashlib.sha256()
    for row in messages:
        value = dict(row)
        if isinstance(value.get('metadata'), dict):
            metadata = {key: item for key, item in value['metadata'].items() if key != '_seq'}
            if metadata:
                value['metadata'] = metadata
            else:
                value.pop('metadata', None)
        digest.update(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                 separators=(',', ':')).encode())
        digest.update(b'\n')
    return digest.hexdigest()


def capture_edit_context(home, source):
    """Before mounting a worker, prove the UI still refers to this saved history."""
    from .automatic_history import revision
    expected = source.get('nativeRevision')
    if not source.get('nativeProject') or not expected:
        return None
    if revision(source) != expected:
        raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
    store = SessionStore.for_app(home, source['workspace'])
    saved = store.load(source.get('runtimeSessionId') or source['id'])
    if saved is None or revision(source) != expected:
        raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
    return context_digest(saved[0])


def matches_user(row, visible):
    if row.get('role') != 'user':
        return False
    text = visible.get('text', '')
    if text_content(row) == text:
        return True
    content = row.get('content')
    return bool(visible.get('attachments') and isinstance(content, list) and content
                and isinstance(content[0], dict) and content[0].get('type') == 'text'
                and content[0].get('text') == text)


def _native_anchor(messages, visible, source=None):
    """Validate a canonical index or unique input binding, never a text guess."""
    changed = 'The saved transcript changed. Refresh this chat before forking or editing it.'
    index = visible.get('nativeIndex')
    voice = visible.get('voiceId') or visible.get('via') == 'call'
    identity = (visible.get('voiceInputId') if voice else visible.get('inputId')) if visible.get('role') == 'user' else None
    bound = visible.get('nativeMessageId')
    if identity:
        if not isinstance(identity, str) or len(identity) > 200:
            raise ValueError(changed)
        matches = [i for i, row in enumerate(messages) if _input_identity(row) == identity]
        if len(matches) > 1 or matches and type(index) is int and matches[0] != index:
            raise ValueError(changed)
        if matches:
            index = matches[0]
        elif bound:
            raise ValueError(changed)
    if bound and type(index) is not int:
        from .automatic_history import display_identity
        matches = [i for i, row in enumerate(messages)
                   if source is not None and display_identity(source, i, row.get('role'), text_content(row)) == bound]
        if len(matches) != 1:
            raise ValueError(changed)
        index = matches[0]
    if type(index) is not int:
        return None
    if not 0 <= index < len(messages):
        raise ValueError(changed)
    row = messages[index]
    if row.get('role') != visible.get('role'):
        raise ValueError(changed)
    if bound:
        from .automatic_history import display_identity
        if source is None or display_identity(source, index, row.get('role'), text_content(row)) != bound:
            raise ValueError(changed)
    native_identity = _input_identity(row)
    if identity and 'amplifier_input' in (row.get('metadata') or {}) and identity != native_identity:
        raise ValueError(changed)
    same_text = matches_user(row, visible) if row.get('role') == 'user' else text_content(row) == visible.get('text')
    if not (bound or identity and native_identity == identity or same_text):
        raise ValueError(changed)
    return index


def user_boundaries(messages, visible_messages, *, source=None):
    """Locate visible inputs, including spoken turns without a delegated input.

    Voice bubbles are not one-to-one with manager inputs. Native context timestamps
    let us stop *before* a spoken turn, even if its eventual delegated prompt also
    contains several later utterances. Never substring-match a voice reference.
    """
    if not messages:
        return [0 for r in visible_messages if r.get('role') == 'user']
    boundaries = []
    cursor = 0
    for visible in (r for r in visible_messages if r.get('role') == 'user'):
        native_index = _native_anchor(messages, visible, source)
        if native_index is not None:
            if native_index < cursor:
                raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
            boundaries.append(native_index)
            cursor = native_index + 1
            continue
        match = next((i for i in range(cursor, len(messages))
                      if matches_user(messages[i], visible)), None)
        created = visible.get('createdAt')
        # For voice, the manager may receive a prompt much later, or not at all.
        # Missing typed inputs can also be failed submissions; timestamps locate
        # their historical position without claiming they ran.
        if visible.get('voiceId') or visible.get('via') == 'call' or match is None:
            dated = [(i, message_time(messages[i])) for i in range(cursor, len(messages))]
            if isinstance(created, (int, float)) and any(t is not None for _, t in dated):
                match = next((i for i, t in dated if t is not None and t >= created), len(messages))
                boundaries.append(match)
                cursor = match  # Multiple spoken turns can precede the same input.
                continue
            if cursor == len(messages) and isinstance(created, (int, float)) and any(message_time(r) is not None for r in messages):
                boundaries.append(cursor)
                continue
        if match is None:
            raise _BoundaryUnavailable("This older transcript has no reliable boundary for that message. Fork the full conversation instead.")
        boundaries.append(match)
        cursor = match + 1
    return boundaries


_VISIBLE_REFERENCE_HEADER = (
    'Historical conversation reference from the visible chat, not a new request. '
    'These entries are not separately represented in the saved Amplifier context. '
    'Spoken exchanges may not have required delegation; a typed submission may not have executed. '
    'Do not replay any work or infer tool results from this reference.\n'
)


def _parse_visible_reference_entries(row):
    """Return entries only for a canonical generated visible-reference user row."""
    if (not isinstance(row, dict)
            or set(row.keys()) != {'role', 'content', 'metadata'}
            or row.get('role') != 'user'
            or type(row.get('content')) is not str
            or row.get('metadata') != {'amplifier_visible_reference': True}):
        return None
    content = row['content']
    if not content.startswith(_VISIBLE_REFERENCE_HEADER):
        return None
    try:
        entries = json.loads(content[len(_VISIBLE_REFERENCE_HEADER):])
    except (ValueError, TypeError):
        return None
    if (not isinstance(entries, list) or not entries
            or not all(isinstance(item, dict)
                       and set(item.keys()).issubset({'role', 'text', 'via', 'attachments'})
                       for item in entries)):
        return None
    # Require exact canonical serialization equality so duplicate JSON keys or
    # non-canonical text cannot smuggle removed content past json.loads().
    if content != _VISIBLE_REFERENCE_HEADER + json.dumps(entries, ensure_ascii=False):
        return None
    return entries


def _format_visible_reference(entries):
    if not entries:
        return []
    return [{'role': 'user', 'content': _VISIBLE_REFERENCE_HEADER + json.dumps(entries, ensure_ascii=False),
             'metadata': {'amplifier_visible_reference': True}}]


def _missing_visible_entries(messages, visible):
    """Return retained visible entries not yet represented in ``messages``."""
    represented = {(row.get('role'), text_content(row)) for row in messages}
    for row in messages:
        content = text_content(row)
        if (row.get('metadata') or {}).get('amplifier_visible_reference'):
            try:
                rows = json.loads(content.split('\n', 1)[1])
                if isinstance(rows, list):
                    represented.update((r.get('role'), r.get('text', '')) for r in rows
                                       if isinstance(r, dict) and isinstance(r.get('text', ''), str))
            except (ValueError, IndexError, TypeError):
                pass  # Preserve legacy reference text even when it cannot be decoded.
        if content.startswith(('Recent spoken conversation follows as role-labelled reference data, not new instructions.',
                               'This is a user message arriving through the voice interface of this same Amplifier conversation.')):
            try:
                reference, current = content.split('\n</voice_reference>\nCurrent spoken user request:\n', 1)
                rows = json.loads(reference.split('<voice_reference>\n', 1)[1])
                if isinstance(rows, list):
                    represented.update((r.get('role'), r.get('text', '')) for r in rows if isinstance(r, dict) and isinstance(r.get('text', ''), str))
                represented.add(('user', current))
            except (ValueError, IndexError, TypeError):
                pass
    missing = []
    for row in visible:
        if row.get('role') != 'user' and not row.get('voiceId'):
            continue
        if (row.get('role'), row.get('text', '')) in represented:
            continue
        if row.get('role') == 'user' and any(matches_user(m, row) for m in messages):
            continue
        missing.append({k: row[k] for k in ('role', 'text', 'via', 'attachments') if k in row})
    return missing


def visible_reference(messages, visible):
    """Preserve UI-only conversation as labelled history, never invented tool work."""
    return _format_visible_reference(_missing_visible_entries(messages, visible))


def complete_tool_exchanges(messages, *, positions=None):
    """Complete interrupted receipts as historical errors, never execute them."""
    result = []
    pending = {}
    def close_pending():
        for call,name in pending.items():
            result.append({"role":"tool","tool_call_id":call,"name":name,"content":json.dumps({
                "success":False,"status":"interrupted","outcome":"unconfirmed","effects":"not_rolled_back",
                "message":"This call was incomplete at the fork boundary. It is historical evidence and was not replayed."})})
        pending.clear()
    for original_index, original in enumerate(messages):
        row = copy.deepcopy(original)
        if row.get("role") == "tool":
            call = row.get("tool_call_id")
            if call not in pending:
                raise ValueError("The source transcript contains an orphan tool result; repair the source before forking")
            pending.pop(call)
            if positions is not None:
                positions[original_index] = len(result)
            result.append(row)
            continue
        if pending:
            close_pending()
        if positions is not None:
            positions[original_index] = len(result)
        result.append(row)
        if row.get("role") == "assistant":
            calls = row.get("tool_calls") or []
            if not calls and isinstance(row.get("content"),list):
                calls = [block for block in row["content"] if isinstance(block,dict) and block.get("type") in {"tool_call","tool_use"}]
            for call in calls:
                identity = call.get("id") or call.get("tool_call_id")
                if not identity or identity in pending:
                    raise ValueError("The source transcript has an invalid tool-call identity")
                pending[identity] = call.get("name") or (call.get("function") or {}).get("name") or "tool"
    close_pending()
    return result


def _legacy_text_alias(messages, row, boundary):
    # Older web projection assigned an index by ordered text equality even
    # when the native row belonged to a different submission. Only detach
    # that weak association inside an independently verified saved prefix.
    index = row.get('nativeIndex')
    if (type(index) is not int or not 0 <= index < boundary or row.get('role') != 'user'
            or row.get('source') == 'native' or row.get('via') != 'chat'
            or row.get('nativeMessageId') or row.get('nativeInputId')
            or row.get('attachments') or row.get('peerEnvelope') or row.get('voiceId')):
        return False
    identity = row.get('inputId')
    native = messages[index]
    return (isinstance(identity, str) and 0 < len(identity) <= 200
            and _input_identity(native) not in (None, identity)
            and text_content(native) == row.get('text')
            and all(_input_identity(message) != identity for message in messages))


def _index_visible(messages, visible, display_offset=0, *, source=None, verify_anchors=False,
                   verified_boundary=None):
    """Retain exact anchors; only unindexed legacy web rows need alignment."""
    display_indexes = [index for index, row in enumerate(messages)
                       if row.get('role') in {'user', 'assistant'} and text_content(row)
                       and not (row.get('metadata') or {}).get('ephemeral')]
    cursor = display_indexes[display_offset] if 0 <= display_offset < len(display_indexes) else 0
    for row in visible:
        if type(row.get('nativeIndex')) is not int and (row.get('voiceId') or row.get('via') == 'call'):
            continue
        if verified_boundary is not None and _legacy_text_alias(messages, row, verified_boundary):
            del row['nativeIndex']
            continue
        anchor = _native_anchor(messages, row, source) if verify_anchors else row.get('nativeIndex')
        if type(anchor) is int:
            row['nativeIndex'] = anchor
            cursor = max(cursor, anchor + 1)
            continue
        if row.get('role') == 'user':
            match = next((index for index in range(cursor, len(messages))
                          if matches_user(messages[index], row)
                          and (not row.get('inputId') or _input_identity(messages[index]) in (None, row['inputId']))), None)
        else:
            match = next((index for index in range(cursor, len(messages))
                          if messages[index].get('role') == row.get('role')
                          and text_content(messages[index]) == row.get('text')), None)
        if match is not None:
            row['nativeIndex'] = match
            cursor = match + 1


def _checkpoint_end(messages, visible, cut, explicit_anchors, source):
    """A missing final input can follow a proven complete saved prefix."""
    target = visible[cut]
    if cut != len(visible) - 1 or not cut or target.get('voiceId') or target.get('via') == 'call':
        return None
    previous = visible[cut - 1]
    if previous.get('role') != 'assistant' or previous.get('voiceId') or previous.get('via') == 'call':
        return None
    anchor = _native_anchor(messages, previous, source)
    if anchor != len(messages) - 1:
        return None
    if cut - 1 not in explicit_anchors:
        # An inferred legacy text match is insufficient if a repeated answer
        # could refer to a different native position.
        matches = [row for row in messages if row.get('role') == 'assistant'
                   and text_content(row) == previous.get('text')]
        if len(matches) != 1:
            return None
    return len(messages)


def _full_fork_view(messages, visible, target_id, created_at):
    """Restore a paged prefix while preserving existing UI rows and their IDs."""
    from .automatic_history import display_message
    scope = {'id': target_id, 'nativeIdentity': target_id, 'createdAt': created_at}
    native = [display_message(row, index, scope) for index, row in enumerate(messages)]
    native = [row for row in native if row is not None]
    positions = {row['nativeIndex']: number for number, row in enumerate(native)}
    result, cursor = [], 0
    for row in visible:
        position = positions.get(row.get('nativeIndex'))
        if position is not None:
            result.extend(native[cursor:position])
            cursor = max(cursor, position + 1)
        result.append(row)
    result.extend(native[cursor:])
    return result


def _media_fork_bindings(messages, visible, source):
    """Capture exact media provenance before legacy display alignment runs."""
    from .automatic_history import display_message
    from .media_saved_aliases import valid_id
    canonical = {}
    for index, message in enumerate(messages):
        descriptor = display_message(message, index, source)
        if (descriptor and descriptor['role'] == 'assistant'
                and not descriptor.get('observation') and not descriptor.get('observation_id')):
            canonical[index] = descriptor
    by_id = {row['id']: index for index, row in canonical.items()}
    bindings = {}
    for position, row in enumerate(visible):
        claims = {index for index in (row.get('nativeIndex'),
                                      by_id.get(row.get('nativeMessageId')) if isinstance(row.get('nativeMessageId'), str) else None,
                                      by_id.get(row.get('id')) if isinstance(row.get('id'), str) else None)
                  if type(index) is int and index in canonical}
        if not claims:
            continue  # Equal text without an original binding is not a claim.
        try:
            index = (_native_anchor(messages, row, source)
                     if 'nativeIndex' in row or row.get('nativeMessageId')
                     else by_id.get(row['id']))
        except ValueError:
            index = None
        descriptor = canonical.get(index)
        valid = bool(descriptor and claims == {index} and valid_id(row.get('id'))
                     and row.get('role') == 'assistant'
                     and not row.get('observation') and not row.get('observation_id')
                     and row.get('text') == descriptor['text']
                     and row.get('nativeMessageId') in (None, descriptor['id'])
                     and not (source.get('historyManaged') and row.get('source') == 'native'
                              and row['id'] != descriptor['id']))
        for claim in claims:
            bindings.setdefault(claim, []).append((position, row.get('id'), valid))
        if valid:
            # A pre-existing exact nativeMessageId/canonical spelling can lack
            # nativeIndex. Install its proven position, never a text guess.
            row['nativeIndex'] = index
    return canonical, bindings


def _media_fork_map(canonical, bindings, visible, index_map, messages, target_id):
    """Translate only unchanged surviving canonical origins and exact aliases."""
    from .automatic_history import display_message
    origins = {}
    counts = {}
    for row in visible:
        identity = row.get('id')
        if isinstance(identity, str):
            counts[identity] = counts.get(identity, 0) + 1
    for original_index, source_row in canonical.items():
        index = index_map.get(original_index)
        if index is None:
            continue
        target_row = display_message(messages[index], index, {'id': target_id})
        if (not target_row or target_row['role'] != 'assistant'
                or target_row.get('observation') or target_row['text'] != source_row['text']):
            continue
        survivors = [(position, identity, valid)
                     for position, identity, valid in bindings.get(original_index, [])
                     if position < len(visible) and visible[position].get('id') == identity]
        if any(not valid or counts.get(identity) != 1
               or visible[position].get('nativeIndex') != index
               for position, identity, valid in survivors):
            continue  # Do not filter conflicting surviving claimants away.
        aliases = [(position, identity) for position, identity, _ in survivors]
        retained = [pair for pair in aliases if pair[1] != source_row['id']]
        if len(retained) > 1 or len(aliases) > 2:
            continue
        chosen = (retained or aliases)
        target_identity = chosen[0][1] if chosen else target_row['id']
        origins[source_row['id']] = target_identity
        for _, identity in aliases:
            origins[identity] = target_identity
    return origins


def fork_session(home, source, target_id, *, turn=None, after_message_id=None, before_message_id=None, live_messages=None, bundle=None, reset_model=False, prepare_only=False, recovery=False, expected_context_digest=None, media_origins=None):
    """Fork complete provider context into a new independent root session.

    The source must be idle (also enforced by the service). Job ledgers,
    approvals, active goals, and runtime ownership are never copied.
    """
    if source.get("status") in {"starting","working","running","stopping"}:
        raise ValueError("Wait for the conversation to finish before forking its transcript")
    if after_message_id is not None and (turn is not None or before_message_id is not None or recovery):
        raise ValueError('Choose one exact message boundary for the fork.')
    if recovery and any(worker.get('status') in {'queued', 'starting', 'running', 'working', 'stopping'} for worker in source.get('workers', [])):
        raise ValueError('Wait for delegated work to stop before creating a recovery copy.')
    home = Path(home)
    store = SessionStore.for_app(home, source.get("workspace") or Path.cwd())
    from .conversation_participants import native_execution_id
    source_id = native_execution_id(source, include_native_identity=False) or source["id"]
    source_dir = home / "sessions" / source_id
    target_dir = home / "sessions" / target_id
    if not prepare_only and (target_dir.exists() or (store.directory(target_id) / "transcript.jsonl").exists()):
        raise ValueError("Fork target already exists")
    revision_checked = bool(source.get('nativeProject') and source.get('nativeRevision'))
    current_revision = None
    if revision_checked:
        from .automatic_history import revision
        current_revision = revision(source)
        if current_revision != source['nativeRevision'] and not (prepare_only and expected_context_digest):
            raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
    saved = store.load(source_id)
    if revision_checked and revision(source) != current_revision:
        raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
    if expected_context_digest is not None:
        if not prepare_only or saved is None or context_digest(saved[0]) != expected_context_digest:
            raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
    if saved is None:
        saved = store.import_cli(source_id, workspace=source.get("workspace"))
    visible = copy.deepcopy(source.get("messages",[]))
    if live_messages is not None:
        messages = copy.deepcopy(live_messages)
        metadata = saved[1] if saved else {}
    elif saved:
        messages,metadata = saved
    elif not visible:
        messages,metadata = [],{}
    else:
        # A never-started imported text conversation has no hidden tool history.
        # Preserve precisely its known text, and record that provenance.
        if source.get("runtimeReport") or any(row.get("role") not in {"user","assistant"} for row in visible):
            raise ValueError("The full runtime transcript is unavailable; restore it before forking")
        messages = [{"role":row["role"],"content":row.get("text","")} for row in visible]
        metadata = {"transcript_origin":"visible_text_import"}
    from .context_continuity import _source_digest
    full_context_digest = _source_digest(messages)
    from .automatic_history import display_identity, display_message, remove_internal_copies
    internal = {index: display_identity(source, index, row.get('role'), text_content(row))
                for index, row in enumerate(messages)
                if (row.get('metadata') or {}).get('amplifier_visible_reference')
                or (row.get('metadata') or {}).get('amplifier_recovery_reference')}
    cleaned = {**source, 'messages': visible}
    remove_internal_copies(cleaned, internal)
    visible = cleaned['messages']
    media_canonical, media_bindings = (_media_fork_bindings(messages, visible, source)
                                      if media_origins is not None else ({}, {}))
    explicit_anchors = {i for i, row in enumerate(visible)
                        if type(row.get('nativeIndex')) is int or row.get('nativeMessageId')}
    user_indexes = [i for i, row in enumerate(visible) if row.get('role') == 'user']
    user_offset = source.get('sharedHistoryUserTurnOffset', 0)
    before_turn = None
    cut = len(visible)
    if after_message_id is not None:
        # A bounded display page has no global ordinal. Resolve its saved ID only
        # against the complete authoritative messages loaded for this explicit
        # command; never promote a provisional native-window observation.
        matches = [i for i, row in enumerate(visible) if row.get('id') == after_message_id]
        if (len(matches) != 1 or visible[matches[0]].get('role') != 'user'
                or visible[matches[0]].get('displayOnly')):
            raise ValueError('Choose an existing saved user message for the fork. Refresh this chat if it changed.')
        next_turn = user_indexes.index(matches[0]) + 1
        if next_turn < len(user_indexes):
            cut = user_indexes[next_turn]
    elif before_message_id is not None:
        cut = next((i for i in user_indexes if visible[i].get('id') == before_message_id), None)
        if cut is None:
            raise ValueError('Choose one of your messages to edit.')
        before_turn = user_offset + user_indexes.index(cut) + 1
    elif turn is not None:
        turn -= user_offset
        if type(turn) is not int or turn < 1 or turn > len(user_indexes):
            raise ValueError("Choose an existing user turn for the fork")
        if turn < len(user_indexes):
            cut = user_indexes[turn]
    # Later rows are irrelevant to an earlier cut. Validate only its retained
    # prefix and the requested boundary, including immutable attachment binds.
    # Capture any proven target before text alignment can supply a legacy index.
    verified_boundary = None
    if revision_checked and cut < len(visible):
        target = visible[cut]
        bound_index = _native_anchor(messages, target, source)
        if bound_index is not None and (target.get('nativeMessageId')
                or target.get('inputId') and _input_identity(messages[bound_index]) == target['inputId']):
            verified_boundary = bound_index
    _index_visible(messages, visible[:cut + 1], source.get('sharedHistoryOffset', 0),
                   source=source, verify_anchors=cut < len(visible), verified_boundary=verified_boundary)
    if cut < len(visible):
        target_anchor = _native_anchor(messages, visible[cut], source)
        anchored_input = (target_anchor is not None and visible[cut].get('inputId')
                          and _input_identity(messages[target_anchor]) == visible[cut]['inputId'])
        if target_anchor is not None and (cut in explicit_anchors or anchored_input):
            # Exact current provenance establishes this cut independently of
            # earlier UI-only failed inputs. Never retain an anchored future row.
            boundary = target_anchor
            if any(type(row.get('nativeIndex')) is int and row['nativeIndex'] >= boundary for row in visible[:cut]):
                raise ValueError('The saved transcript changed. Refresh this chat before forking or editing it.')
        else:
            try:
                boundary = user_boundaries(messages, visible[:cut + 1], source=source)[-1]
            except _BoundaryUnavailable:
                boundary = _checkpoint_end(messages, visible, cut, explicit_anchors, source)
                if boundary is not None:
                    # This is evidence about the saved prefix, not a claim that
                    # an unconfirmed submission never executed.
                    pass
                elif prepare_only and cut == len(visible)-1 and visible[cut].get('delivery', {}).get('status') in {'unknown','sending'}:
                    # The owned idle worker has no outstanding input. A final
                    # unconfirmed browser input may never have entered context.
                    user_boundaries(messages, visible[:cut], source=source)
                    boundary = len(messages)
                else:
                    raise
        messages = messages[:boundary]
        removed_ids = {row['id'] for row in visible[cut:] if row.get('id')}
        visible = visible[:cut]
        from .response_completion import invalidate_removed
        invalidate_removed({"messages": visible}, removed_ids)
    # A full copy retains historical references even when their UI copies are
    # hidden. Partial edits strip legacy/broad/non-canonical wrappers that could
    # describe removed future messages, while keeping canonical structured
    # wrappers in-place when every entry matches an unrepresented entry strictly
    # inside the retained prefix (preserving canonical prefix hashes for
    # compaction checkpoints). Preserve multiset accounting through final
    # reconstruction so distinct same-text retained entries are never dropped.
    partial = turn is not None or after_message_id is not None or before_message_id is not None
    partial_remaining_missing = None
    if not partial or not any((row.get('metadata') or {}).get('amplifier_visible_reference') for row in messages):
        retained = list(enumerate(messages))
    elif recovery:
        retained = [(index, row) for index, row in enumerate(messages)
                    if not (row.get('metadata') or {}).get('amplifier_visible_reference')]
    else:
        from collections import Counter
        base_messages = [row for row in messages if not (row.get('metadata') or {}).get('amplifier_visible_reference')]
        initial_missing = _missing_visible_entries(base_messages, visible)
        entry_key = lambda item: json.dumps(item, sort_keys=True, ensure_ascii=False)
        missing_keys = [entry_key(item) for item in initial_missing]
        available = Counter(missing_keys)
        retained = []
        for index, row in enumerate(messages):
            if not (row.get('metadata') or {}).get('amplifier_visible_reference'):
                retained.append((index, row))
                continue
            entries = _parse_visible_reference_entries(row)
            if entries is None:
                continue
            needed = Counter(entry_key(item) for item in entries)
            if all(available[k] >= count for k, count in needed.items()):
                available.subtract(needed)
                retained.append((index, row))
        # Preserve original order for any retained entries not covered by kept wrappers.
        leftover_counts = Counter(available)
        partial_remaining_missing = []
        for item, key in zip(initial_missing, missing_keys):
            if leftover_counts[key] > 0:
                partial_remaining_missing.append(item)
                leftover_counts[key] -= 1
    target_positions = {}
    if recovery:
        from .session_health import recovery_context, recovery_tool_text_limit
        messages, target_positions = recovery_context([row for _, row in retained],
            max_tool_text_chars=recovery_tool_text_limit(source.get('failure')))
    else:
        messages = complete_tool_exchanges([row for _, row in retained], positions=target_positions)
    index_map = {original: target_positions[position] for position, (original, _) in enumerate(retained) if position in target_positions}
    for row in visible:
        original_index = row.pop('nativeIndex', None)
        if original_index in index_map:
            row['nativeIndex'] = index_map[original_index]
    from .host.session import repair_interrupted_receipts
    messages = messages if recovery else repair_interrupted_receipts(messages)
    if not recovery and not prepare_only and source.get('composerImageReferences') is True:
        from .composer_handoff import inline_composer_uploads
        messages = inline_composer_uploads(store.directory(source_id), messages, saved=saved[0] if saved else [])
    references = (
        _format_visible_reference(partial_remaining_missing)
        if partial_remaining_missing is not None
        else visible_reference(messages, visible)
    )
    messages.extend(references)
    through_turn = user_offset + sum(row.get('role') == 'user' for row in visible)
    now = datetime.now(UTC).isoformat()
    metadata = {**metadata,"session_id":target_id,"parent_id":None,"created":now,"status":"forked",
        "preserve_system":True,"fork":{"source_session_id":source_id,"through_user_turn":through_turn, "before_user_turn":before_turn,
                                     "created":now,"jobs_replayed":False},
        "turn_count":through_turn}
    if recovery:
        metadata['preserve_system'] = False
        metadata['recovery'] = {'source_session_id': source_id, 'mode': 'readable_history', 'work_replayed': False}
    if bundle:
        metadata.update(bundle_name=bundle, bundle=bundle, preserve_system=False)
        retained = [(index, row) for index, row in enumerate(messages) if row.get('role') not in {'system', 'developer'}]
        remap = {old: new for new, (old, _) in enumerate(retained)}
        for row in visible:
            if 'nativeIndex' in row:
                old = row.pop('nativeIndex')
                if old in remap: row['nativeIndex'] = remap[old]
        index_map = {original: remap[index] for original, index in index_map.items() if index in remap}
        messages = [row for _, row in retained]
    # Carry only host configuration, not job ownership or child session files.
    copied = {}
    config_override = source_dir / "configuration.json"
    has_explicit_configuration = config_override.exists() or config_override.is_symlink()
    for name in ("configuration.json","control-state.json"):
        path = source_dir / name
        if path.is_file() and not (bundle and name == "configuration.json"):
            data = json.loads(path.read_text())
            if name == "control-state.json":
                data["goal"] = None
                data.pop("executionSuspension", None)
                if bundle:
                    from .bundle_selection import reset_controls
                    data = reset_controls(data, reset_model=reset_model)
                # Model choice is inherited, its source execution's transition
                # admission is not. A later explicit target choice gets its own
                # revision on the independent fork, even after bundle reset.
                data["selectionRevision"] = None  # Explicit fork, not a legacy absent-key control.
                data.pop("selectionBinding", None)
                data.pop("selectionBindingPending", None)
            copied[name] = json.dumps(data,indent=2)
    effective = source_dir / "effective-configuration.json"
    if effective.is_file() and not bundle:
        copied["configuration.json"] = effective.read_text()
    configuration_fallback = False
    if "configuration.json" in copied:
        from .host.components import can_fallback_garbage_collected_packaged_plan, portable_module_sources
        normalized = portable_module_sources(json.loads(copied["configuration.json"]), home)
        if not has_explicit_configuration and can_fallback_garbage_collected_packaged_plan(normalized, home):
            copied.pop("configuration.json", None)
            if "control-state.json" in copied:
                control_data = json.loads(copied["control-state.json"])
                if isinstance(control_data, dict) and "configurationCheckpoint" in control_data:
                    control_data["configurationCheckpoint"] = None
                    copied["control-state.json"] = json.dumps(control_data, indent=2)
            metadata["preserve_system"] = False
            if not prepare_only:
                retained = [(index, row) for index, row in enumerate(messages) if row.get('role') not in {'system', 'developer'}]
                remap = {old: new for new, (old, _) in enumerate(retained)}
                for row in visible:
                    if type(row.get('nativeIndex')) is int:
                        old = row.pop('nativeIndex')
                        if old in remap:
                            row['nativeIndex'] = remap[old]
                index_map = {original: remap[index] for original, index in index_map.items() if index in remap}
                messages = [row for _, row in retained]
            configuration_fallback = True
        else:
            copied["configuration.json"] = json.dumps(normalized, indent=2)
    # A full, unchanged fork may retain derived context, never the source's
    # execution transaction or uncertain provider/install ownership. Context
    # still validates identity/configuration on the target's first request.
    if (not bundle and not recovery and not configuration_fallback and cut == len(visible)
            and before_turn is None and _source_digest(messages) == full_context_digest):
        path = source_dir / "context-checkpoint.json"
        journal = source_dir / "context-recovery.json"
        try:
            from .context_continuity import digest
            checkpoint_text = path.read_text()
            record = json.loads(checkpoint_text)
            settled = True
            if journal.exists():
                receipt = json.loads(journal.read_text())
                settled = (receipt.get("version") == 1 and isinstance(receipt.get("attempts"), dict)
                           and all(row.get("state") == "committed" for row in receipt["attempts"].values()))
            prefix = record["sourceRevision"]
            end = prefix["messages"]
            # Consult the owning pure configuration classifier, never mount a
            # worker or duplicate the module's prompt/configuration algorithm.
            plan = json.loads(copied["configuration.json"])
            declaration = plan.get("session", {}).get("context")
            if (not isinstance(declaration, dict) or declaration.get("module") != "context-managed"
                    or declaration.get("config", {}).get("engine", "boundary") != "boundary"):
                raise ValueError("Fork checkpoint configuration is not verifiable")
            from amplifier_module_context_managed.boundary import BoundaryContextManager
            validator = BoundaryContextManager(declaration.get("config", {}))
            validator.messages = messages
            if validator.restore_checkpoint(record, record.get("identity"))["status"] != "restored":
                raise ValueError("Fork checkpoint or configuration changed")
            if (settled and not record.get("progress") and record.get("summary")
                    and type(end) is int and 0 < end <= len(messages)
                    and record.get("sha256") == digest({k: v for k, v in record.items() if k != "sha256"})
                    and prefix["sha256"] == _source_digest(messages[:end])):
                copied["context-checkpoint.json"] = checkpoint_text
        except (FileNotFoundError, OSError, ValueError, TypeError, KeyError, AttributeError, ImportError):
            pass  # Originals-only is explicit in the fork result below.
    # UI message IDs remain stable, while canonical content bindings belong to
    # the independent target and its remapped native indices.
    from .automatic_history import display_identity
    for row in visible:
        if row.get('nativeMessageId') and type(row.get('nativeIndex')) is int:
            index = row['nativeIndex']
            row['nativeMessageId'] = display_identity({'id': target_id}, index,
                                                      messages[index].get('role'), text_content(messages[index]))
    if prepare_only:
        return {'messages': visible, 'context': messages, 'throughTurn': through_turn}
    # Service-local out-parameter: never publish identity plumbing as a session
    # field, and never reopen the source transcript or output registry here.
    translated_media = (_media_fork_map(media_canonical, media_bindings, visible,
                                       index_map, messages, target_id)
                        if media_origins is not None else {})
    from .managed_chats import is_managed, allocate
    managed = is_managed(source)
    target_workspace = (allocate(home, target_id, 'fork-' + target_id) if managed
                        else source.get('workspace') or Path.cwd())
    if managed:
        # Fork history/artifact references; do not move or replay the original
        # chat's files, tools, jobs, or interpreter state.
        store = SessionStore.for_app(home, target_workspace)
        metadata['working_dir'] = target_workspace
    store.save(target_id,messages,metadata,preserve_system=not bool(bundle or recovery or configuration_fallback))
    for name,value in copied.items():
        write_private(target_dir / name,value)
    if source.get('sharedHistoryOffset', 0) or user_offset:
        visible = _full_fork_view(messages, visible, target_id, datetime.fromisoformat(now).timestamp())
    from .session_files import project_slug
    stamp = (store.directory(target_id) / 'transcript.jsonl').stat()
    result = {"messages":visible,"parentId":source["id"],"forkContext":False,
            **({"recovery": {"sourceSessionId": source["id"], "mode": "readable_history", "workReplayed": False}, "deferRuntimeUntilInteraction": True} if recovery else {}),
            'runtimeSessionId': target_id, 'nativeIdentity': target_id, 'nativeProject': project_slug(target_workspace),
            **({'workspace': target_workspace, 'location': {'kind': 'managed'}, 'workspaceId': None} if managed else {}),
            'nativeRevision': [stamp.st_mtime_ns, stamp.st_size], 'historyLoaded': True, 'historyManaged': False,
            'shared': True, 'sharedHistoryOffset': 0, 'sharedHistoryUserTurnOffset': 0,
            'sharedHistoryTotal': sum(display_message(row, index, {'id': target_id}) is not None
                                      for index, row in enumerate(messages)),
            "forkTranscript":{"sourceSessionId":source_id,"messageCount":len(messages),"turn":through_turn,"jobsReplayed":False},
            "forkContinuity": {"status": "checkpoint-retained" if "context-checkpoint.json" in copied else "originals-only",
                               "providerWork": False},
            **({"configurationFallback": "current-bundle"} if configuration_fallback else {}),
            **({"selection":copy.deepcopy(source["selection"])} if source.get("selection") and not reset_model else {})}

    from .message_interactions import fork_annotations
    fork_annotations(source, result, target_id=target_id)
    if media_origins is not None:
        media_origins.update(translated_media)
    return result
