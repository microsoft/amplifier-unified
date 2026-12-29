"""Current ACP permission requests, with no local remembered-policy store."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
import unicodedata
import uuid
import weakref

from .approval_policy import NAMESPACE
from .errors import AppError


CANCELLED = {'outcome': {'outcome': 'cancelled'}}
MAX_APPROVAL_TEXT_CHARS = 65536
MAX_APPROVAL_CONTENT_ITEMS = 64
MAX_APPROVAL_LOCATIONS = 64
MAX_APPROVAL_LOCATION_CHARS = 512
MAX_APPROVAL_OPTION_TEXT_CHARS = 1024
_OBSERVED_TOOL_LIMIT = 64
_OBSERVED_ENTRY_MAX_BYTES = MAX_APPROVAL_TEXT_CHARS * 2
_OBSERVED_TURN_MAX_BYTES = 512 * 1024
_TOOL_INHERIT_FIELDS = ('title', 'name', 'kind', 'rawInput', 'content', 'locations')
_OBSERVED_COMPARE_FIELDS = ('rawInput', 'name', 'kind', 'locations', '_meta', 'title', 'content')


def _json_dump(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    except (TypeError, ValueError):
        return str(value)


def _field_digest(value):
    if value is None:
        return None
    return hashlib.sha256(_json_dump(value).encode('utf-8', errors='replace')).hexdigest()


def _estimate_json_bytes(value):
    return len(_json_dump(value).encode('utf-8', errors='replace'))


def _format_content_item(item):
    if not isinstance(item, dict):
        return None
    item_type = item.get('type')
    if item_type == 'content' and isinstance(item.get('content'), dict):
        inner = item['content']
        inner_type = inner.get('type')
        if inner_type == 'text' and isinstance(inner.get('text'), str) and inner['text']:
            return inner['text']
        if inner_type in {'image', 'audio'}:
            return f"[{inner_type}: {inner.get('mimeType') or 'binary'}]"
        if inner_type == 'resource' and isinstance(inner.get('resource'), dict):
            resource = inner['resource']
            if isinstance(resource.get('text'), str) and resource['text']:
                return resource['text']
            uri = resource.get('uri') or resource.get('mimeType') or 'binary'
            return f"[resource: {uri}]"
        if inner_type == 'resource_link' and isinstance(inner.get('uri'), str) and inner['uri']:
            return f"[resource: {inner['uri']}]"
        return None
    if item_type == 'text' and isinstance(item.get('text'), str) and item['text']:
        return item['text']
    if item_type == 'diff' and isinstance(item.get('path'), str) and item['path']:
        lines = [f"Diff: {item['path']}"]
        if isinstance(item.get('oldText'), str) and item['oldText']:
            lines.append('--- before\n' + item['oldText'])
        if isinstance(item.get('newText'), str):
            lines.append('+++ after\n' + item['newText'])
        return '\n'.join(lines)
    if item_type == 'terminal' and isinstance(item.get('terminalId'), str) and item['terminalId']:
        return f"Terminal: {item['terminalId']}"
    return None


def _extract_content_text(content):
    """Extract readable text/diff/terminal details from ACP ToolCallUpdate.content."""
    if not isinstance(content, list):
        return None
    parts = [part for item in content if (part := _format_content_item(item))]
    return '\n\n'.join(parts) if parts else None


def _bound_locations(locations):
    if not isinstance(locations, list):
        return [], None, False, 0, 0
    orig_chars = len(_json_dump(locations))
    formatted = []
    bounded_raw = []
    seen = set()
    truncated = False
    for item in locations:
        if not isinstance(item, dict):
            continue
        path = item.get('path')
        if not isinstance(path, str) or not path.strip():
            continue
        clean_path = path.strip()
        if len(clean_path) > MAX_APPROVAL_LOCATION_CHARS:
            clean_path = clean_path[:MAX_APPROVAL_LOCATION_CHARS]
            truncated = True
        line = item.get('line')
        has_line = type(line) is int and line >= 0
        entry = f'{clean_path}:{line}' if has_line else clean_path
        if entry in seen:
            continue
        if len(formatted) >= MAX_APPROVAL_LOCATIONS:
            truncated = True
            break
        seen.add(entry)
        formatted.append(entry)
        raw_entry = {'path': clean_path}
        if has_line:
            raw_entry['line'] = line
        bounded_raw.append(raw_entry)
    if orig_chars > MAX_APPROVAL_TEXT_CHARS:
        truncated = True
    shown_chars = len(_json_dump(bounded_raw)) if truncated else orig_chars
    return formatted, bounded_raw, truncated, orig_chars, shown_chars


def _strip_large_binary_fields(value, max_binary_chars=256):
    if isinstance(value, dict):
        result = {}
        changed = False
        for key, item in value.items():
            if key in {'data', 'blob'} and isinstance(item, str) and len(item) > max_binary_chars:
                changed = True
                continue
            cleaned, item_changed = _strip_large_binary_fields(item, max_binary_chars)
            result[key] = cleaned
            changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        result = []
        changed = False
        for item in value:
            cleaned, item_changed = _strip_large_binary_fields(item, max_binary_chars)
            result.append(cleaned)
            changed = changed or item_changed
        return result, changed
    return value, False


def _bound_strings_in_value(value, remaining):
    if isinstance(value, str):
        if len(value) <= remaining[0]:
            remaining[0] -= len(value)
            return value, False
        clipped = value[:max(0, remaining[0])]
        remaining[0] = 0
        return clipped, True
    if isinstance(value, dict):
        result = {}
        changed = False
        for key, item in value.items():
            bounded, item_changed = _bound_strings_in_value(item, remaining)
            result[key] = bounded
            changed = changed or item_changed
        return result, changed
    if isinstance(value, list):
        result = []
        changed = False
        for item in value:
            bounded, item_changed = _bound_strings_in_value(item, remaining)
            result.append(bounded)
            changed = changed or item_changed
        return result, changed
    return value, False


def _bound_content(content, limit=MAX_APPROVAL_TEXT_CHARS):
    if content is None:
        return None, False, 0, 0
    orig_chars = len(_json_dump(content))
    if not isinstance(content, list):
        if orig_chars <= limit:
            return content, False, orig_chars, orig_chars
        bounded_text = _json_dump(content)[:limit]
        return bounded_text, True, orig_chars, len(bounded_text)
    if len(content) <= MAX_APPROVAL_CONTENT_ITEMS and orig_chars <= limit:
        return content, False, orig_chars, orig_chars
    truncated = len(content) > MAX_APPROVAL_CONTENT_ITEMS or orig_chars > limit
    items = [copy.deepcopy(item) for item in content[:MAX_APPROVAL_CONTENT_ITEMS]]
    items, _ = _strip_large_binary_fields(items)
    shown_chars = len(_json_dump(items))
    if shown_chars > limit:
        budget = [max(0, limit - max(256, len(items) * 64))]
        items, _ = _bound_strings_in_value(items, budget)
        shown_chars = len(_json_dump(items))
    if shown_chars > limit:
        trimmed = []
        remaining_bytes = limit - 2
        for item in items:
            rendered = _json_dump(item)
            if len(rendered) + 1 <= remaining_bytes:
                trimmed.append(item)
                remaining_bytes -= len(rendered) + 1
            else:
                summary = rendered[:max(0, remaining_bytes - 48)]
                if summary:
                    trimmed.append({'type': 'content', 'content': {'type': 'text', 'text': summary}})
                break
        items = trimmed
        shown_chars = len(_json_dump(items))
    return items, truncated, orig_chars, shown_chars


def _bound_options(choices):
    bounded = []
    truncated = False
    orig_chars = len(_json_dump(choices))
    for row in choices:
        item = copy.deepcopy(row)
        for field in ('name', 'description'):
            val = item.get(field)
            if isinstance(val, str) and len(val) > MAX_APPROVAL_OPTION_TEXT_CHARS:
                item[field] = val[:MAX_APPROVAL_OPTION_TEXT_CHARS]
                truncated = True
        if '_meta' in item and len(_json_dump(item['_meta'])) > MAX_APPROVAL_OPTION_TEXT_CHARS:
            item.pop('_meta', None)
            truncated = True
        bounded.append(item)
    shown_chars = len(_json_dump(bounded))
    if shown_chars > MAX_APPROVAL_TEXT_CHARS:
        trimmed = []
        budget = MAX_APPROVAL_TEXT_CHARS - 2
        for item in bounded:
            compact = {'optionId': item['optionId'], 'name': item['name'], 'kind': item['kind']}
            size = len(_json_dump(compact)) + 1
            if size <= budget:
                trimmed.append(compact)
                budget -= size
            else:
                truncated = True
        bounded = trimmed
        shown_chars = len(_json_dump(bounded))
        truncated = True
    return bounded, truncated, orig_chars, shown_chars


def _meta_claims_truncated(meta):
    if not isinstance(meta, dict):
        return False
    if (meta.get('truncated') is True
            or meta.get('upstreamTruncated') is True
            or meta.get('originalUnavailable') is True):
        return True
    truncation = meta.get('truncation')
    if isinstance(truncation, dict):
        return (truncation.get('truncated') is True
                or truncation.get('originalUnavailable') is True)
    return False


def _bound_text(text, limit=MAX_APPROVAL_TEXT_CHARS):
    if len(text) <= limit:
        return text, False, len(text)
    return text[:limit], True, len(text)


def _bound_details(value, limit=MAX_APPROVAL_TEXT_CHARS):
    if isinstance(value, str):
        return _bound_text(value, limit)
    try:
        rendered = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        rendered = str(value)
    if len(rendered) <= limit:
        return value, False, len(rendered)
    return rendered[:limit], True, len(rendered)


def _bound_observed_field(key, value):
    if key == 'title' and isinstance(value, str):
        bounded, trunc, orig = _bound_text(value, MAX_APPROVAL_TEXT_CHARS)
        return bounded, (orig, len(bounded)) if trunc else None
    if key == 'rawInput':
        bounded, trunc, orig = _bound_details(value, MAX_APPROVAL_TEXT_CHARS)
        shown = len(bounded) if isinstance(bounded, str) else MAX_APPROVAL_TEXT_CHARS
        return bounded, (orig, shown) if trunc else None
    if key == 'content':
        bounded, trunc, orig, shown = _bound_content(value, MAX_APPROVAL_TEXT_CHARS)
        return bounded, (orig, shown) if trunc else None
    if key == 'locations':
        _, bounded_raw, trunc, orig, shown = _bound_locations(value)
        return (bounded_raw if trunc else copy.deepcopy(value)), (orig, shown) if trunc else None
    if key in {'name', 'kind'} and isinstance(value, str):
        bounded, trunc, orig = _bound_text(value, MAX_APPROVAL_OPTION_TEXT_CHARS)
        return bounded, (orig, len(bounded)) if trunc else None
    return copy.deepcopy(value), None


def _build_card(identity, agent_id, binding, tool, choices, prior=None):
    merged_tool = copy.deepcopy(tool)
    prior_fields = prior.get('fields', {}) if isinstance(prior, dict) and 'fields' in prior else (
        prior if isinstance(prior, dict) else {}
    )
    prior_truncated = prior.get('truncated', {}) if isinstance(prior, dict) else {}
    inherited_truncated = {}
    for key in _TOOL_INHERIT_FIELDS:
        if key not in merged_tool and key in prior_fields:
            merged_tool[key] = copy.deepcopy(prior_fields[key])
            if key in prior_truncated:
                inherited_truncated[key] = prior_truncated[key]

    bounded_records = []

    raw_title = merged_tool.get('title')
    title_shown = raw_title
    title_truncated = False
    if isinstance(raw_title, str):
        title_shown, title_truncated, title_orig = _bound_text(raw_title)
        if title_truncated:
            bounded_records.append(('title', title_orig, len(title_shown)))
        elif 'title' in inherited_truncated:
            orig_c, shown_c = inherited_truncated['title']
            title_truncated = True
            bounded_records.append(('title', orig_c, shown_c))

    content_text = _extract_content_text(merged_tool.get('content'))
    content_shown, content_truncated, content_orig, content_shown_chars = _bound_content(
        merged_tool.get('content')
    )
    if content_truncated:
        bounded_records.append(('content', content_orig, content_shown_chars))
    elif 'content' in inherited_truncated:
        orig_c, shown_c = inherited_truncated['content']
        content_truncated = True
        bounded_records.append(('content', orig_c, shown_c))

    locations, locations_raw, locations_truncated, loc_orig, loc_shown_chars = _bound_locations(
        merged_tool.get('locations')
    )
    if locations_truncated:
        bounded_records.append(('locations', loc_orig, loc_shown_chars))
    elif 'locations' in inherited_truncated:
        orig_c, shown_c = inherited_truncated['locations']
        locations_truncated = True
        bounded_records.append(('locations', orig_c, shown_c))

    prompt_raw = content_text or (raw_title if isinstance(raw_title, str) and raw_title else None) or 'Review this agent’s requested action.'
    prompt_shown, prompt_truncated, prompt_orig = _bound_text(prompt_raw)
    if prompt_truncated:
        bounded_records.append(('prompt', prompt_orig, len(prompt_shown)))

    details_present = 'rawInput' in merged_tool
    details_shown, details_truncated, details_orig = (
        _bound_details(merged_tool['rawInput']) if details_present else (None, False, 0)
    )
    if details_truncated:
        bounded_records.append(('details', details_orig, len(details_shown) if isinstance(details_shown, str) else MAX_APPROVAL_TEXT_CHARS))
    elif 'rawInput' in inherited_truncated:
        orig_c, shown_c = inherited_truncated['rawInput']
        details_truncated = True
        bounded_records.append(('details', orig_c, shown_c))

    bounded_choices, options_truncated, opt_orig, opt_shown_chars = _bound_options(choices)
    if options_truncated:
        bounded_records.append(('options', opt_orig, opt_shown_chars))

    tool_for_card = copy.deepcopy(merged_tool)
    if title_truncated and isinstance(title_shown, str):
        tool_for_card['title'] = title_shown
    if details_truncated:
        tool_for_card['rawInput'] = details_shown
    if content_truncated and 'content' in tool_for_card:
        tool_for_card['content'] = content_shown
    if locations_truncated and 'locations' in tool_for_card:
        tool_for_card['locations'] = locations_raw
    for small_field in ('name', 'kind'):
        val = tool_for_card.get(small_field)
        if isinstance(val, str) and len(val) > MAX_APPROVAL_OPTION_TEXT_CHARS:
            tool_for_card[small_field] = val[:MAX_APPROVAL_OPTION_TEXT_CHARS]
            bounded_records.append((small_field, len(val), MAX_APPROVAL_OPTION_TEXT_CHARS))
    if '_meta' in tool_for_card:
        meta_size = len(_json_dump(tool_for_card['_meta']))
        if meta_size > MAX_APPROVAL_TEXT_CHARS:
            tool_for_card.pop('_meta', None)
            bounded_records.append(('_meta', meta_size, 0))
    if 'rawOutput' in tool_for_card:
        out_shown, out_truncated, out_orig = _bound_details(tool_for_card['rawOutput'])
        if out_truncated:
            tool_for_card['rawOutput'] = out_shown
            bounded_records.append(('rawOutput', out_orig, len(out_shown) if isinstance(out_shown, str) else MAX_APPROVAL_TEXT_CHARS))

    card = {'id': identity, 'source': 'external', 'status': 'pending',
            'agentId': agent_id, 'agentLabel': binding['label'],
            'title': (title_shown if isinstance(title_shown, str) and title_shown else None) or 'Permission requested',
            'prompt': prompt_shown,
            'options': bounded_choices, 'toolCall': tool_for_card, 'createdAt': time.time()}
    if details_present:
        card['details'] = details_shown
    if locations:
        card['locations'] = locations
    _apply_truncation_metadata(card, binding['label'], tool, bounded_records)
    return card


def _apply_truncation_metadata(card, agent_label, tool, bounded_records):
    if bounded_records:
        fields = []
        for field_name, _, _ in bounded_records:
            if field_name not in fields:
                fields.append(field_name)
        largest = max(bounded_records, key=lambda row: row[1])
        card['truncated'] = True
        card['truncation'] = {
            'source': 'host',
            'originalUnavailable': True,
            'reason': ('This approval request exceeded the host display limit and was '
                       'truncated before reaching the client. The complete original text is unavailable.'),
            'fields': fields,
            'originalChars': largest[1],
            'shownChars': largest[2],
        }
        return
    meta = tool.get('_meta')
    if _meta_claims_truncated(meta):
        meta_trunc = meta.get('truncation') if isinstance(meta, dict) and isinstance(meta.get('truncation'), dict) else {}
        original_unavailable = meta_trunc.get('originalUnavailable', True) is not False
        card['truncated'] = True
        card['upstreamTruncated'] = True
        card['truncation'] = {
            'source': 'upstream',
            'originalUnavailable': original_unavailable,
            'reason': (f"{agent_label} sent an already-truncated request without full details; "
                       'the complete original text is unavailable to Amplifier.'),
        }


def _apply_policy_metadata(card, tool, choices, initialization_metadata):
    metadata = tool.get('_meta')
    scope = metadata.get(NAMESPACE) if isinstance(metadata, dict) else None
    scope = scope if isinstance(scope, dict) else {}
    description = scope.get('description')
    profile = initialization_metadata.get(NAMESPACE)
    profile = profile if isinstance(profile, dict) else {}
    if (type(profile.get('version')) is int and profile['version'] == 1
            and profile.get('owner') == 'instance' and profile.get('reusableRequests') is True
            and profile.get('producer') == scope.get('producer')
            and type(scope.get('version')) is int and scope['version'] == 1
            and isinstance(scope.get('producer'), str) and scope['producer']
            and isinstance(scope.get('key'), str) and len(scope['key']) == 64
            and all(c in '0123456789abcdef' for c in scope['key'])
            and scope.get('authorityLifetime') in {'request', 'conversation'}
            and any(row['optionId'] == scope.get('allowOptionId') and row['kind'] == 'allow_once' for row in choices)
            and isinstance(description, str)
            and len(description.encode('utf-8', errors='replace')) <= 512
            and not any(unicodedata.category(c) == 'Cc' for c in description)):
        card['policyDescription'] = description
        card['authorityLifetime'] = scope['authorityLifetime']


class ExternalApprovals:
    def __init__(self, owner):
        self.owner, self.service = owner, owner.service
        self.pending = {}
        self._observed_tools = {}
        self._pending_tool_digests = {}

    def _current(self, session, agent_id, turn, remote):
        from .shared_conversation import is_shared

        if self.owner.closing or turn.participant.session_id != remote:
            return False
        try:
            binding, _, _ = self.owner.selected(session, agent_id)
        except (AppError, ValueError):
            return False
        if binding.get('sessionId') != remote:
            return False
        if is_shared(session):
            shared = self.owner.shared
            return (shared.turns.get((session['id'], agent_id)) is turn
                    and turn.speaking and shared._valid(session, turn))
        return (self.owner.turns.get(session['id']) is turn and turn.agent_id == agent_id
                and turn.dispatched and not turn.stop
                and session.get('interruptionRevision', 0) == turn.revision)

    @staticmethod
    def _stopped(session, turn):
        return turn.stop or session.get('interruptionRevision', 0) != turn.revision

    async def request(self, sid, agent_id, turn, tool_call, options):
        tool = tool_call.model_dump(mode='json', by_alias=True, exclude_none=True)
        choices = [option.model_dump(mode='json', by_alias=True, exclude_none=True) for option in options]
        identifiers = [row['optionId'] for row in choices]
        if not choices or len(set(identifiers)) != len(identifiers):
            return copy.deepcopy(CANCELLED)
        remote = turn.participant.session_id
        identity = 'external:' + str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        try:
            async with self.service.lock:
                session = self.service._session(sid)
                if not self._current(session, agent_id, turn, remote):
                    if self.owner.closing or self._stopped(session, turn):
                        # A stopped RPC is cancellation, not a refusal that an
                        # agent may treat as permission to try another action.
                        raise asyncio.CancelledError()
                    return copy.deepcopy(CANCELLED)
                self.expire(session, turn=turn, tool_call_id=tool['toolCallId'])
                human_origin = bool(getattr(turn, 'human_origin', False))
                if self.service.access_mode.external_approval_full(session, human_origin=human_origin):
                    # Host Full access authorizes this action, never a new
                    # remembered rule in another agent's policy store.
                    once = next((row for row in choices if row['kind'] == 'allow_once'), None)
                    if once:
                        return {'outcome': {'outcome': 'selected', 'optionId': once['optionId']}}
                binding, _, _ = self.owner.selected(session, agent_id)
                prior = self._observed_tools.get(id(turn), {}).get(tool.get('toolCallId'))
                prior_digests = prior.get('digests', {}) if isinstance(prior, dict) else {}
                baseline_digests = {}
                for key in _OBSERVED_COMPARE_FIELDS:
                    if key in tool:
                        baseline_digests[key] = _field_digest(tool[key])
                    elif key in prior_digests:
                        baseline_digests[key] = prior_digests[key]
                card = _build_card(identity, agent_id, binding, tool, choices, prior)
                _apply_policy_metadata(card, tool, choices, turn.participant.initialization_metadata)
                card['requestHash'] = hashlib.sha256(json.dumps(
                    {'card': card, 'sessionId': sid, 'remoteSessionId': remote,
                     'inputId': turn.input_id, 'revision': turn.revision},
                    sort_keys=True, ensure_ascii=False).encode()).hexdigest()
                self.pending[identity] = (sid, agent_id, turn, remote, future, card)
                self._pending_tool_digests[identity] = baseline_digests
                session['approvals'].append(card)
                self.service._activity(session, 'approval', 'Waiting for your approval')
                self.service._publish_changes(sessions={sid})
            return await future
        finally:
            async with self.service.lock:
                self._pending_tool_digests.pop(identity, None)
                current = self.pending.pop(identity, None)
                if current and current[-1]['status'] == 'pending':
                    current[-1].update(status='expired', resolutionReason='external_request_ended')
                    self.service._publish_changes(sessions={sid})

    async def decide(self, args, origin, command_id, *, admission_check, expected_revision):
        identity = command_id or str(uuid.uuid4())
        fingerprint = hashlib.sha256(json.dumps(['approval.respond', args, origin], sort_keys=True).encode()).hexdigest()
        async with self.service.lock:
            if origin not in {'ui', 'user'}:
                raise AppError('This permission request must be answered by the user.', 403)
            previous = self.service.db.execute('SELECT fingerprint,receipt FROM commands WHERE id=?', (identity,)).fetchone()
            if previous:
                if previous[0] != fingerprint:
                    raise AppError('This command ID was already used with different contents.', 409)
                return {**json.loads(previous[1]), 'duplicate': True}
            if admission_check is not None:
                admission_check()
            if expected_revision is not None and expected_revision != self.service.state['revision']:
                raise AppError('The app changed. Refresh its state and retry.', 409)
            session = self.service._session(args.get('sessionId'))
            current = self.pending.get(args['id'])
            card = current[-1] if current else None
            before = copy.deepcopy(card)
            values = self.respond(session, args, origin)
            receipt = {'accepted': True, 'commandAction': 'approval.respond',
                       'result': {'id': args['id'], 'optionId': args['optionId'], 'delivery': 'selected'}}
            tasks = self.commit(session, [values], [(card, before)], identity, fingerprint, receipt)
        for task in tasks:
            await asyncio.shield(task)
        return receipt

    def commit(self, session, replies, snapshots, identity, fingerprint, receipt):
        """Save decisions, then transfer their callbacks to the host's lifetime.

        Called under the host lock. Neither the requesting browser's lifetime
        nor a failed projection can discard a committed choice. The ordinary
        command receipt distinguishes a failed write from post-commit failure;
        it is not a policy store or authority to recreate an expired callback.
        """
        try:
            self.service.db.execute('INSERT INTO commands VALUES(?,?,?)', (identity, fingerprint, json.dumps(receipt)))
            self.service._save_changes(sessions={session['id']})
        except BaseException:
            self.service.db.rollback()
            if not self.service.db.execute('SELECT 1 FROM commands WHERE id=?', (identity,)).fetchone():
                for card, before in snapshots:
                    card.clear()
                    card.update(before)
                raise
        tasks = [self.service._task(self.deliver(*reply)) for reply in replies]
        try:
            self.service._publish_progress(session_ids={session['id']}, record_only=True)
        except Exception:
            logging.getLogger(__name__).warning(
                'External approval saved; display notification deferred.', exc_info=True)
        return tasks

    def commit_full(self, session, replies, snapshots):
        identity = 'external-approval:' + str(uuid.uuid4())
        revisions = [card.get('accessRevision') for card, _ in snapshots]
        fingerprint = hashlib.sha256(json.dumps(
            ['access.full.settle', session['id'], replies,
             self.service.access_mode.snapshot(session)['revision'], revisions], sort_keys=True).encode()).hexdigest()
        receipt = {'accepted': True, 'commandAction': 'access.full.settle',
                   'result': {'selected': [{'id': reply[1], 'optionId': reply[2]} for reply in replies]}}
        return self.commit(session, replies, snapshots, identity, fingerprint, receipt)

    def respond(self, session, args, origin):
        """Validate one current choice under the host lock, before saving it."""
        if origin not in {'ui', 'user'}:
            raise AppError('This permission request must be answered by the user.', 403)
        current = self.pending.get(args['id'])
        if current is None or current[0] != session['id']:
            raise AppError('This permission request is no longer pending.', 409)
        _, agent_id, turn, remote, future, card = current
        if (card['status'] != 'pending' or future.done()
                or not self._current(session, agent_id, turn, remote)):
            raise AppError('This permission request is no longer pending.', 409)
        if args.get('expectedRequestHash') != card['requestHash']:
            raise AppError('The request changed. Review it before deciding.', 409)
        choice = next((row for row in card['options'] if row['optionId'] == args.get('optionId')), None)
        if choice is None:
            raise AppError('Choose an option offered by this agent.', 409)
        decision = 'allow' if choice['kind'].startswith('allow_') else 'deny'
        expected = 'allow' if args['decision'] in {'allow', 'approve'} else 'deny'
        if decision != expected or args.get('comment'):
            raise AppError('This agent requires its exact offered choice, without a separate note.', 409)
        card.update(status=decision, selectedOptionId=choice['optionId'], selectedOptionKind=choice['kind'])
        # Dispatch publishes the durable selected choice before waking the
        # callback. This records a decision, not proof of an executed effect.
        return session['id'], args['id'], choice['optionId']

    def allow_once(self, session, card, *, access_revision=None):
        current = self.pending.get(card['id'])
        if current is None or current[-1] is not card or current[0] != session['id']:
            return None
        _, agent_id, turn, remote, future, _ = current
        if (card['status'] != 'pending' or future.done()
                or not self._current(session, agent_id, turn, remote)):
            return None
        choice = next((row for row in card['options'] if row['kind'] == 'allow_once'), None)
        if choice is None:
            return None
        if access_revision is None:
            human_origin = bool(getattr(turn, 'human_origin', False))
            access_revision = self.service.access_mode.external_approval_policy(
                session, human_origin=human_origin)['revision']
        card.update(status='allow', selectedOptionId=choice['optionId'], selectedOptionKind='allow_once',
                    approvedBy='full-access', accessRevision=access_revision)
        return session['id'], card['id'], choice['optionId']

    async def deliver(self, sid, identity, option_id):
        async with self.service.lock:
            current = self.pending.get(identity)
            if current is None or current[0] != sid:
                return
            _, agent_id, turn, remote, future, card = current
            if future.done():
                return
            session = self.service._session(sid)
            human_origin = bool(getattr(turn, 'human_origin', False))
            if (not self._current(session, agent_id, turn, remote)
                    or card.get('approvedBy') == 'full-access'
                    and not self.service.access_mode.external_approval_full(
                        session, card['accessRevision'], human_origin=human_origin)):
                card.update(status='expired', resolutionReason='external_request_ended')
                if not self.owner.closing and not self._stopped(session, turn):
                    future.set_result(copy.deepcopy(CANCELLED))
                self.service._publish_changes(sessions={sid})
                return
            future.set_result({'outcome': {'outcome': 'selected', 'optionId': option_id}})

    def expire(self, session, *, turn=None, tool_call_id=None, resolve=True, terminal=False):
        """End callbacks when their owning turn/request ends; never recreate one."""
        for sid, _, current, _, future, card in list(self.pending.values()):
            if (sid != session['id'] or turn is not None and current is not turn
                    or tool_call_id is not None and card['toolCall'].get('toolCallId') != tool_call_id):
                continue
            if not future.done():
                card.update(status='expired', resolutionReason='external_request_ended')
                # Stop sends session/cancel first. Its remote cancellation (or
                # bounded transport retirement) owns the pending RPC lifetime;
                # do not wake a waiting agent with an ordinary refusal first.
                if terminal:
                    # A terminal turn cannot leave an incoming permission RPC
                    # resident on a reusable ACP connection. Cancel that RPC,
                    # without manufacturing an ordinary permission refusal.
                    future.cancel()
                elif resolve and not self.owner.closing and not self._stopped(session, current):
                    future.set_result(copy.deepcopy(CANCELLED))

    def observe(self, session, turn, update):
        identity = update.get('toolCallId')
        terminal = update.get('status') in {'completed', 'failed'}
        for pending_id, (sid, _, current, _, _, card) in list(self.pending.items()):
            if sid != session['id'] or current is not turn or card['toolCall'].get('toolCallId') != identity:
                continue
            digests = self._pending_tool_digests.get(pending_id)
            if digests is not None:
                changed = any(
                    key in update and _field_digest(update[key]) != digests.get(key)
                    for key in _OBSERVED_COMPARE_FIELDS
                )
            else:
                changed = any(key in update and update[key] != card['toolCall'].get(key)
                              for key in _OBSERVED_COMPARE_FIELDS)
            if changed or terminal:
                self.expire(session, turn=turn, tool_call_id=identity)
        if not isinstance(identity, str) or not identity:
            return
        turn_key = id(turn)
        if terminal:
            bucket = self._observed_tools.get(turn_key)
            if bucket is not None:
                bucket.pop(identity, None)
                if not bucket:
                    self._observed_tools.pop(turn_key, None)
            return
        bucket = self._observed_tools.get(turn_key)
        if bucket is None:
            bucket = {}
            self._observed_tools[turn_key] = bucket
            weakref.finalize(turn, self._observed_tools.pop, turn_key, None)
        record = bucket.pop(identity, None) or {'fields': {}, 'digests': {}, 'truncated': {}, 'bytes': 0}
        for key in _TOOL_INHERIT_FIELDS:
            if key in update and update[key] is not None:
                record['digests'][key] = _field_digest(update[key])
                bounded_val, trunc_info = _bound_observed_field(key, update[key])
                record['fields'][key] = bounded_val
                if trunc_info is not None:
                    record['truncated'][key] = trunc_info
                else:
                    record['truncated'].pop(key, None)
        entry_bytes = _estimate_json_bytes(record['fields'])
        if entry_bytes > _OBSERVED_ENTRY_MAX_BYTES:
            for drop_key in ('content', 'rawInput', 'locations', 'title'):
                if entry_bytes <= _OBSERVED_ENTRY_MAX_BYTES:
                    break
                if drop_key in record['fields']:
                    orig_size = _estimate_json_bytes(record['fields'].pop(drop_key))
                    prev_orig = record['truncated'].get(drop_key, (orig_size, 0))[0]
                    record['truncated'][drop_key] = (max(prev_orig, orig_size), 0)
                    entry_bytes = _estimate_json_bytes(record['fields'])
        record['bytes'] = entry_bytes
        bucket[identity] = record
        total_bytes = sum(row['bytes'] for row in bucket.values())
        while len(bucket) > _OBSERVED_TOOL_LIMIT or (total_bytes > _OBSERVED_TURN_MAX_BYTES and len(bucket) > 1):
            evicted_key = next(iter(bucket))
            if evicted_key == identity:
                break
            evicted = bucket.pop(evicted_key)
            total_bytes -= evicted['bytes']

    @staticmethod
    def restore(session):
        for card in session.get('approvals', []):
            if card.get('source') == 'external' and card.get('status') == 'pending':
                card.update(status='expired', resolutionReason='host_restarted')
