"""Bounded projection of the host-final ChatRequest, never a wire reconstruction.

Only explicit public text/schema/tool-call fields are inspected. Reasoning text,
opaque provider blocks, and binary media payloads are never stored.
"""
from __future__ import annotations

import hashlib
import json
import math
import re

_REMINDER_SOURCE_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:/@-]{0,119}$')
_REMINDER_WRAPPER_TAGS = frozenset({'<system-reminders>', '</system-reminders>'})

CATEGORIES = (
    ('instructions', 'Instructions & files'),
    ('tooldefs', 'Tool definitions'),
    ('conversation', 'Conversation & results'),
    ('media', 'Thinking & media'),
    ('summary', 'Compacted summary'),
    ('reminders', 'Reminders'),
)
CATEGORY_LABELS = {**dict(CATEGORIES), 'tools': 'Tools & media'}
_CATEGORY_RESERVES = {'instructions': 128, 'tooldefs': 512, 'summary': 16, 'reminders': 64}
_BODY_PRIORITY = {'instructions': 0, 'tooldefs': 1, 'summary': 2, 'reminders': 3, 'conversation': 4, 'media': 5}

MAX_ITEMS = 2_048
MAX_TEXT_CHARS = 4_000_000
MAX_ITEM_CHARS = 120_000
MAX_ITEM_BYTES = 480_000
MAX_BODY_BYTES = 16_000_000
MAX_VISITS = 8_192
TOOL_VISIT_RESERVE = 512
TAIL_MESSAGE_RESERVE = 256
PREFIX_HEAD_RESERVE = 1_024
METHOD = 'ceil(Unicode code points / 4) per text span; not a tokenizer'

_MISSING = object()


def field(value, key, default=None):
    return value.get(key, default) if isinstance(value, dict) else getattr(value, key, default)


def number(value):
    return value if type(value) is int and 0 <= value <= 10**10 else None


def _reject_json_constant(token):
    raise ValueError(f'non-standard JSON constant: {token}')


def _measure_structured_chars(value, *, max_nodes=4096, max_depth=24):
    """Non-copying bounded JSON-like character estimator; returns int or None."""
    nodes = max_nodes

    def visit(item, depth=0):
        nonlocal nodes
        nodes -= 1
        if nodes < 0 or depth > max_depth:
            return None
        if item is None:
            return 4
        if type(item) is bool:
            return 4 if item else 5
        if type(item) is int:
            return len(str(item))
        if type(item) is float:
            return len(str(item)) if math.isfinite(item) else None
        if isinstance(item, str):
            return len(item) + 2
        if isinstance(item, dict):
            if len(item) > nodes:
                return None
            total = 2
            for idx, (k, v) in enumerate(item.items()):
                if not isinstance(k, str):
                    return None
                child_len = visit(v, depth + 1)
                if child_len is None:
                    return None
                total += len(k) + 3 + child_len + (1 if idx else 0)
            return total
        if isinstance(item, (list, tuple)):
            if len(item) > nodes:
                return None
            total = 2
            for idx, child in enumerate(item):
                child_len = visit(child, depth + 1)
                if child_len is None:
                    return None
                total += child_len + (1 if idx else 0)
            return total
        return None

    return visit(value)


def bounded_copy(value, *, max_nodes=4096, max_chars=MAX_ITEM_CHARS, max_depth=22):
    """Synchronously snapshot mutable JSON-like structures under strict bounds."""
    nodes, chars = max_nodes, max_chars

    def visit(item, depth=0):
        nonlocal nodes, chars
        nodes -= 1
        if nodes < 0 or depth > max_depth:
            raise ValueError('oversized structure')
        if item is None or type(item) in (bool, int):
            return item
        if type(item) is float:
            if not math.isfinite(item):
                raise ValueError('non-finite float')
            return item
        if isinstance(item, str):
            chars -= len(item)
            if chars < 0:
                raise ValueError('oversized structure')
            return item
        if isinstance(item, dict):
            if len(item) > nodes:
                raise ValueError('oversized structure')
            out = {}
            for k, v in item.items():
                if not isinstance(k, str):
                    raise ValueError('unsupported structure key')
                chars -= len(k)
                if chars < 0:
                    raise ValueError('oversized structure')
                out[k] = visit(v, depth + 1)
            return out
        if isinstance(item, (list, tuple)):
            if len(item) > nodes:
                raise ValueError('oversized structure')
            return [visit(child, depth + 1) for child in item]
        raise ValueError('unsupported structure value')

    return visit(value)


def bounded_schema(value, *, limit=MAX_ITEM_CHARS):
    """Encode a schema without first copying or escaping an oversized string."""
    remaining, nodes = min(MAX_ITEM_CHARS, limit), 4096
    parts = []

    def emit(text):
        nonlocal remaining
        remaining -= len(text)
        if remaining < 0:
            raise ValueError('oversized schema')
        parts.append(text)

    def visit(item, depth=0):
        nonlocal nodes
        nodes -= 1
        if depth > 24 or nodes < 0:
            raise ValueError('oversized schema')
        if isinstance(item, str):
            if len(item) > remaining:
                raise ValueError('oversized schema')
            emit(json.dumps(item, ensure_ascii=False))
        elif item is None or type(item) in (bool, int, float):
            emit(json.dumps(item, allow_nan=False))
        elif isinstance(item, dict):
            if len(item) > nodes:
                raise ValueError('oversized schema')
            emit('{')
            for index, (k, child) in enumerate(item.items()):
                if not isinstance(k, str):
                    raise ValueError('unsupported schema')
                if index:
                    emit(',')
                visit(k, depth + 1)
                emit(':')
                visit(child, depth + 1)
            emit('}')
        elif isinstance(item, (list, tuple)):
            if len(item) > nodes:
                raise ValueError('oversized schema')
            emit('[')
            for index, child in enumerate(item):
                if index:
                    emit(',')
                visit(child, depth + 1)
            emit(']')
        else:
            raise ValueError('unsupported schema')

    visit(value)
    return ''.join(parts)


def _split_tagged_blocks(text, opening, closing, attr_end='">', max_attr=2000, source_pattern=None):
    """Monotonic bounded wrapper parser; yields (source_or_none, body) spans."""
    position = 0
    cursor = 0
    while True:
        start = text.find(opening, cursor)
        if start < 0:
            break
        label_start = start + len(opening)
        label_end = text.find(attr_end, label_start, min(len(text), label_start + max_attr + len(attr_end)))
        if label_end < 0:
            cursor = label_start
            continue
        candidate_source = text[label_start:label_end]
        if source_pattern is not None and not source_pattern.match(candidate_source):
            # Prose example like <system-reminder source="...">: skip past it monotonically.
            cursor = label_end + len(attr_end)
            continue
        body_start = label_end + len(attr_end)
        end = text.find(closing, body_start)
        if end < 0:
            break
        if start > position:
            prefix = text[position:start]
            if prefix.strip():
                yield None, prefix
        yield candidate_source, text[body_start:end]
        position = end + len(closing)
        cursor = position
    if position == 0:
        yield None, text
    elif position < len(text):
        tail = text[position:]
        if tail.strip():
            yield None, tail


def _select_with_reserves(candidates, *, max_items=MAX_ITEMS):
    """Reserve per-category slots so instructions/tools/recent tail are never starved."""
    if len(candidates) <= max_items:
        return candidates, []
    by_cat = {}
    for idx, entry in enumerate(candidates):
        by_cat.setdefault(entry['category'], []).append(idx)
    kept = set()
    for cat, reserve in _CATEGORY_RESERVES.items():
        for idx in by_cat.get(cat, [])[:reserve]:
            kept.add(idx)
    remaining = max_items - len(kept)
    if remaining > 0:
        tail_indices = [idx for idx, entry in enumerate(candidates)
                        if idx not in kept and entry['category'] in ('conversation', 'media')]
        for idx in reversed(tail_indices):
            if remaining <= 0:
                break
            kept.add(idx)
            remaining -= 1
    if remaining > 0:
        for idx in range(len(candidates)):
            if idx not in kept and remaining > 0:
                kept.add(idx)
                remaining -= 1
    selected = [entry for idx, entry in enumerate(candidates) if idx in kept]
    omitted = [entry for idx, entry in enumerate(candidates) if idx not in kept]
    return selected, omitted


def _entry_estimate_chars(entry):
    if isinstance(entry.get('text'), str):
        return len(entry['text'])
    chars = entry.get('characters')
    return chars if isinstance(chars, int) else None


def _extract_tool_call_fields(tc, *, copy_budget=MAX_TEXT_CHARS):
    """Support both Amplifier ToolCall(name, arguments) and OpenAI function-wrapped dicts.

    Returns (call_id, name, parsed_dict_or_none, raw_str_len_or_none, status_code, parse_cost).
    Unparseable, non-dict, explicit-None, NaN/Infinity, or oversized JSON strings fail
    closed to metadata-only (never wrapped in {'raw': ...}). Parse work is always charged
    against copy_budget regardless of parse success or recording consent.
    """
    tc_id = field(tc, 'id')
    name = field(tc, 'name')
    args_obj = field(tc, 'arguments', _MISSING)
    if args_obj is _MISSING:
        args_obj = field(tc, 'input', _MISSING)
    func = field(tc, 'function')
    if func is not None:
        if not name:
            name = field(func, 'name')
        if args_obj is _MISSING:
            args_obj = field(func, 'arguments', _MISSING)
    if args_obj is _MISSING:
        return tc_id, name, {}, None, None, 0
    if args_obj is None:
        return tc_id, name, None, None, 'tool_args_unattributed', 0
    if isinstance(args_obj, str):
        raw_len = len(args_obj)
        if raw_len > MAX_ITEM_CHARS:
            return tc_id, name, None, raw_len, 'item_size_bound', 0
        if raw_len > copy_budget:
            return tc_id, name, None, raw_len, 'body_budget_bound', 0
        try:
            parsed = json.loads(args_obj, parse_constant=_reject_json_constant)
        except (ValueError, TypeError, RecursionError):
            return tc_id, name, None, raw_len, 'tool_args_unattributed', raw_len
        if not isinstance(parsed, dict):
            return tc_id, name, None, raw_len, 'tool_args_unattributed', raw_len
        return tc_id, name, parsed, raw_len, None, raw_len
    if isinstance(args_obj, dict):
        return tc_id, name, args_obj, None, None, 0
    return tc_id, name, None, None, 'tool_args_unattributed', 0


def _snapshot_tool_call(name, args_obj, *, bodies, copy_budget, raw_len=None, status_code=None):
    """Snapshot a tool call's structured arguments synchronously under a shared budget.

    Returns (entry_dict, chars_consumed, hit_bound).
    """
    name_str = name if isinstance(name, str) and name else None
    label = f'Tool call · {name_str}' if bodies and name_str else 'Tool call'
    tool_field = name_str if bodies else None
    if status_code is not None or not isinstance(args_obj, dict):
        oversized = status_code == 'item_size_bound'
        hit = status_code in ('item_size_bound', 'body_budget_bound')
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': tool_field,
            'characters': raw_len,
            'oversized': oversized,
            'unavailableCode': status_code or 'tool_args_unattributed',
        }, 0, hit)

    wrapper_overhead = len(name_str or '') + 28
    est_args = _measure_structured_chars(args_obj)
    if est_args is None:
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': tool_field,
            'characters': raw_len,
            'unavailableCode': 'tool_args_unattributed',
        }, 0, True)
    est_total = est_args + wrapper_overhead
    if not bodies:
        oversized = est_total > MAX_ITEM_CHARS
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': None,
            'characters': est_total,
            'oversized': oversized,
            'unavailableCode': 'item_size_bound' if oversized else 'not_recorded',
        }, 0, oversized)
    if est_total > MAX_ITEM_CHARS or est_total > copy_budget:
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': tool_field,
            'characters': est_total,
            'oversized': est_total > MAX_ITEM_CHARS,
            'unavailableCode': 'item_size_bound' if est_total > MAX_ITEM_CHARS else 'body_budget_bound',
        }, 0, True)
    try:
        args_copy = bounded_copy(args_obj, max_chars=min(MAX_ITEM_CHARS, copy_budget))
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': tool_field,
            'characters': est_total,
            'structured': {'tool': name_str or '', 'arguments': args_copy},
            'unavailableCode': None,
        }, est_total, False)
    except (ValueError, TypeError):
        return ({
            'category': 'conversation', 'itemKind': 'tool_call', 'label': label,
            'toolName': tool_field,
            'characters': est_total,
            'oversized': est_total > MAX_ITEM_CHARS,
            'unavailableCode': 'item_size_bound' if est_total > MAX_ITEM_CHARS else 'tool_args_unattributed',
        }, 0, True)


def snapshot_request(request, *, bodies=False, work=None):
    """Synchronous immutable snapshot at final admission (no regexes or hashing)."""
    work = work if work is not None else {}
    work.update(messages=0, blocks=0, tools=0, wrapperCharacters=0)
    tool_entries = []
    visits_exhausted = False
    bounded = False
    scan_remaining = MAX_TEXT_CHARS
    copy_budget = MAX_TEXT_CHARS

    # 1. Walk tool definitions FIRST with their own reserved visit slice so a long
    # conversation never starves tool definitions.
    tools_seq = field(request, 'tools', ()) or ()
    tool_visits = TOOL_VISIT_RESERVE
    for index, tool in enumerate(tools_seq):
        if tool_visits <= 0:
            visits_exhausted = True
            break
        tool_visits -= 1
        work['tools'] += 1
        raw_desc = field(tool, 'description', '')
        description = '' if raw_desc is None else raw_desc
        schema = field(tool, 'parameters', field(tool, 'input_schema', {}))
        name = field(tool, 'name')
        name_str = name if isinstance(name, str) and name else None
        label = f'Tool · {name_str}' if bodies and name_str else f'Tool schema {index + 1}'
        try:
            if not isinstance(description, str):
                raise ValueError('unsupported schema description')
            limit = min(MAX_ITEM_CHARS, copy_budget) - len(description) - 1
            if limit < 0:
                raise ValueError('oversized schema description')
            text = description + '\n' + bounded_schema(schema, limit=limit)
            copy_budget -= len(text)
            tool_entries.append({
                'category': 'tooldefs', 'itemKind': 'tool_def', 'label': label,
                'text': text, 'source': None,
                'toolName': name_str if bodies else None,
                'unavailableCode': None,
            })
        except (ValueError, TypeError):
            est = _measure_structured_chars(schema)
            est_total = (len(description) + 1 + est) if isinstance(description, str) and est is not None else None
            is_oversized = est_total is not None and est_total > MAX_ITEM_CHARS
            is_budget = not is_oversized and est_total is not None and est_total > copy_budget
            bounded = True
            tool_entries.append({
                'category': 'tooldefs', 'itemKind': 'tool_def', 'label': label,
                'toolName': name_str if bodies else None,
                'characters': est_total,
                'oversized': is_oversized,
                'unavailableCode': 'oversized_schema' if is_oversized else 'body_budget_bound' if is_budget else 'unsupported_message',
            })

    # 2. Walk messages: reserve a head slice for prefix instructions/summaries and
    # walk the newest tail NEWEST-FIRST with all remaining visits so neither the
    # newest turns nor prefix instructions are ever starved.
    messages_raw = field(request, 'messages', ()) or ()
    messages_list = messages_raw if isinstance(messages_raw, (list, tuple)) else list(messages_raw)
    msg_visits_total = MAX_VISITS - (TOOL_VISIT_RESERVE - tool_visits)

    def walk_one_message(index, message, rem):
        nonlocal visits_exhausted, bounded, scan_remaining, copy_budget
        entries = []

        def push_text(category, label, text, *, item_kind='text', source=None, tool_name=None):
            entries.append({
                'category': category, 'itemKind': item_kind, 'label': label,
                'text': text, 'source': source, 'toolName': tool_name,
                'unavailableCode': None,
            })

        rem -= 1
        work['messages'] += 1
        role = field(message, 'role', '')
        metadata = field(message, 'metadata', {}) or {}
        metadata = metadata if isinstance(metadata, dict) else {}
        if len(metadata) > 32:
            entries.append({'category': 'media', 'itemKind': 'opaque', 'label': 'Unclassified message',
                            'unavailableCode': 'metadata_bound'})
            visits_exhausted = True
            return entries, rem
        if any(isinstance(k, str) and 'compaction' in k[:200] for k in metadata):
            entries.append({'category': 'summary', 'itemKind': 'native_compaction',
                            'label': 'Native compacted state', 'unavailableCode': 'opaque_compaction'})
            return entries, rem
        category = (
            'summary' if metadata.get('source') == 'context-managed'
            else 'reminders' if metadata.get('ephemeral')
            else 'instructions' if role in {'system', 'developer'}
            else 'conversation'
        )
        msg_name = field(message, 'name')
        msg_name = msg_name if isinstance(msg_name, str) and msg_name else None
        content = field(message, 'content')
        blocks = [{'type': 'text', 'text': content}] if isinstance(content, str) else content or []
        if not isinstance(blocks, (list, tuple)):
            entries.append({'category': category, 'itemKind': 'opaque', 'label': f'Message {index + 1}',
                            'unavailableCode': 'unsupported_message'})
            return entries, rem

        seen_call_ids = set()
        seen_content_calls = 0

        for block in blocks:
            if rem <= 0:
                visits_exhausted = True
                break
            rem -= 1
            work['blocks'] += 1
            kind = field(block, 'type')
            if kind == 'text':
                text = field(block, 'text', '')
                if not isinstance(text, str):
                    continue
                if category == 'summary':
                    label = 'Compacted summary'
                    item_kind = 'summary'
                elif role == 'tool':
                    label = f'Tool · {msg_name}' if bodies and msg_name else f'Tool {index + 1}'
                    item_kind = 'tool_result'
                else:
                    role_title = role.title() if role in {'system', 'developer', 'user', 'assistant', 'tool'} else 'Message'
                    label = f'{role_title} {index + 1}'
                    item_kind = 'text'

                # Charge scan_remaining BEFORE scanning substrings so unsuccessful scans
                # cannot bypass the synchronous scan cap.
                if category == 'instructions' and len(text) <= scan_remaining:
                    scan_remaining -= len(text)
                    work['wrapperCharacters'] += len(text)
                    if '<context_file paths="' in text:
                        for source, span in _split_tagged_blocks(text, '<context_file paths="', '</context_file>'):
                            if source is not None:
                                push_text(category, source if bodies else 'Instruction file', span,
                                          item_kind='instruction_file', source=source)
                            else:
                                push_text(category, f'{label} · instruction text', span, item_kind='instruction_text')
                    else:
                        push_text(category, label, text, item_kind=item_kind)
                elif category == 'reminders' and len(text) <= scan_remaining:
                    scan_remaining -= len(text)
                    work['wrapperCharacters'] += len(text)
                    if '<system-reminder source="' in text:
                        for source, span in _split_tagged_blocks(
                            text, '<system-reminder source="', '</system-reminder>',
                            source_pattern=_REMINDER_SOURCE_RE,
                        ):
                            if source is not None:
                                rem_label = f'Reminder · {source}' if bodies else 'Reminder'
                                push_text(category, rem_label, span, item_kind='reminder', source=source if bodies else None)
                            else:
                                cleaned = span.strip()
                                if cleaned in _REMINDER_WRAPPER_TAGS:
                                    continue
                                if cleaned.startswith('<system-reminders>'):
                                    cleaned = cleaned[len('<system-reminders>'):].strip()
                                if cleaned.endswith('</system-reminders>'):
                                    cleaned = cleaned[:-len('</system-reminders>')].strip()
                                if not cleaned:
                                    continue
                                rem_label = 'Reminder · System guidance' if bodies else 'Reminder'
                                push_text(category, rem_label, span, item_kind='reminder')
                    else:
                        push_text(category, label, text, item_kind=item_kind)
                else:
                    push_text(category, label, text, item_kind=item_kind,
                              tool_name=msg_name if bodies and role == 'tool' else None)
            elif kind == 'tool_call':
                call_id = field(block, 'id')
                if isinstance(call_id, str) and call_id:
                    seen_call_ids.add(call_id)
                seen_content_calls += 1
                tc_id, tc_name, tc_args, raw_len, code, parse_cost = _extract_tool_call_fields(block, copy_budget=copy_budget)
                copy_budget = max(0, copy_budget - parse_cost)
                entry, used, hit = _snapshot_tool_call(
                    tc_name, tc_args, bodies=bodies, copy_budget=copy_budget,
                    raw_len=raw_len, status_code=code,
                )
                copy_budget = max(0, copy_budget - max(0, used - parse_cost))
                bounded = bounded or hit
                entries.append(entry)
            elif kind == 'tool_result':
                output_val = field(block, 'output', field(block, 'content', ''))
                if isinstance(output_val, str):
                    push_text('conversation', f'Tool result {index + 1}', output_val, item_kind='tool_result')
                else:
                    entries.append({'category': 'conversation', 'itemKind': 'tool_result', 'label': f'Tool result {index + 1}',
                                    'unavailableCode': 'unsupported_message'})
            elif kind == 'thinking':
                thinking_text = field(block, 'thinking', '')
                chars = len(thinking_text) if isinstance(thinking_text, str) else None
                entries.append({'category': 'media', 'itemKind': 'thinking', 'label': f'Thinking · Assistant {index + 1}',
                                'characters': chars, 'unavailableCode': 'thinking_metadata_only'})
            elif kind in ('redacted_thinking', 'reasoning'):
                data = field(block, 'data', field(block, 'content'))
                if isinstance(data, (bytes, bytearray)):
                    byte_len, chars = len(data), None
                elif isinstance(data, str):
                    # Avoid synchronous UTF-8 encoding of arbitrarily large strings.
                    byte_len = len(data.encode('utf-8', 'replace')) if len(data) <= MAX_ITEM_CHARS else None
                    chars = len(data)
                else:
                    byte_len, chars = None, None
                entries.append({'category': 'media', 'itemKind': 'thinking', 'label': f'Reasoning · Assistant {index + 1}',
                                'characters': chars, 'bytes': byte_len, 'unavailableCode': 'thinking_metadata_only'})
            elif kind == 'image':
                src = field(block, 'source', {})
                media_type = src.get('media_type') if isinstance(src, dict) else None
                data = src.get('data') if isinstance(src, dict) else None
                byte_len = len(data) if isinstance(data, (str, bytes, bytearray)) else None
                img_label = f'Image · {media_type}' if bodies and isinstance(media_type, str) and media_type else 'Image attachment'
                entries.append({'category': 'media', 'itemKind': 'image', 'label': img_label,
                                'bytes': byte_len, 'unavailableCode': 'media_metadata_only'})
            else:
                entries.append({'category': 'media', 'itemKind': 'opaque', 'label': 'Opaque block',
                                'unavailableCode': 'opaque_block'})

        # Deduplicate message.tool_calls directly under the visit budget without
        # allocating an unbounded intermediate list.
        tool_calls = field(message, 'tool_calls') or ()
        if isinstance(tool_calls, (list, tuple)) and tool_calls:
            skip_all = (seen_content_calls and not seen_call_ids and len(tool_calls) == seen_content_calls)
            if not skip_all:
                for tc in tool_calls:
                    if rem <= 0:
                        visits_exhausted = True
                        break
                    rem -= 1
                    tc_id = field(tc, 'id')
                    if isinstance(tc_id, str) and tc_id and tc_id in seen_call_ids:
                        continue
                    tc_id, tc_name, tc_args, raw_len, code, parse_cost = _extract_tool_call_fields(tc, copy_budget=copy_budget)
                    copy_budget = max(0, copy_budget - parse_cost)
                    entry, used, hit = _snapshot_tool_call(
                        tc_name, tc_args, bodies=bodies, copy_budget=copy_budget,
                        raw_len=raw_len, status_code=code,
                    )
                    copy_budget = max(0, copy_budget - max(0, used - parse_cost))
                    bounded = bounded or hit
                    entries.append(entry)
        return entries, rem

    # Unified newest-first tail + protected leading prefix traversal (applies to ALL
    # history lengths, including short block-heavy histories <= 256 messages).
    lead = 0
    while lead < len(messages_list) and lead < 64:
        m = messages_list[lead]
        r = field(m, 'role', '')
        md = field(m, 'metadata', {}) or {}
        if r in {'system', 'developer'} or (isinstance(md, dict) and (md.get('source') == 'context-managed' or any(isinstance(k, str) and 'compaction' in k[:200] for k in md))):
            lead += 1
        else:
            break
    split_at = max(lead, len(messages_list) - TAIL_MESSAGE_RESERVE)
    prefix_reserve = PREFIX_HEAD_RESERVE if split_at > 0 else 0
    tail_budget = max(0, msg_visits_total - prefix_reserve)
    tail_chunks = []
    rem = tail_budget
    for index in range(len(messages_list) - 1, split_at - 1, -1):
        if rem <= 0:
            visits_exhausted = True
            break
        chunk, rem = walk_one_message(index, messages_list[index], rem)
        tail_chunks.append(chunk)
    tail_chunks.reverse()
    tail_entries = [entry for chunk in tail_chunks for entry in chunk]

    prefix_entries = []
    if split_at > 0:
        prefix_budget = min(msg_visits_total, prefix_reserve + rem)
        rem = prefix_budget
        for index in range(split_at):
            if rem <= 0:
                visits_exhausted = True
                break
            chunk, rem = walk_one_message(index, messages_list[index], rem)
            prefix_entries.extend(chunk)
    message_entries = prefix_entries + tail_entries

    candidates = message_entries + tool_entries
    for order, entry in enumerate(candidates):
        entry['_order'] = order

    selected, omitted_entries = _select_with_reserves(candidates, max_items=MAX_ITEMS)
    omitted_chars = 0
    omitted_tokens = 0
    omitted_unknown = False
    for entry in omitted_entries:
        est = _entry_estimate_chars(entry)
        if est is None:
            if entry['category'] != 'media':
                omitted_unknown = True
        else:
            omitted_chars += est
            if entry['category'] != 'media' and est > 0:
                omitted_tokens += (est + 3) // 4
    omitted_stats = None
    if omitted_entries or visits_exhausted:
        omitted_stats = {
            'items': len(omitted_entries),
            'characters': omitted_chars,
            'tokens': omitted_tokens,
            'complete': not visits_exhausted and not omitted_unknown,
        }
    return {
        'bodies': bodies,
        'entries': selected,
        'omittedStats': omitted_stats,
        'bounded': bool(bounded or omitted_entries or visits_exhausted),
    }


def _redact_label(redact, value, *, max_len, scan_limit=2048):
    """Sanitize lone surrogates, redact bounded original first, then truncate."""
    clean = value[:scan_limit].encode('utf-8', 'replace').decode('utf-8')
    safe, _ = redact(clean, limit=scan_limit + 64)
    return safe[:max_len]


def finalize_projection(snapshot):
    """Run redaction, hashing, and priority-ordered body allocation off the event loop."""
    from .provider_recording import make_redactor
    bodies = bool(snapshot['bodies'])
    entries = snapshot['entries']
    omitted_stats = snapshot['omittedStats']
    bounded = bool(snapshot['bounded'])
    redact = make_redactor() if bodies else None

    remaining_body_chars = MAX_TEXT_CHARS
    remaining_body_bytes = MAX_BODY_BYTES

    priority_order = sorted(
        range(len(entries)),
        key=lambda i: (_BODY_PRIORITY.get(entries[i]['category'], 9),
                       -entries[i]['_order'] if entries[i]['category'] == 'conversation' else entries[i]['_order']),
    )

    items = [None] * len(entries)
    texts = {}

    for idx in priority_order:
        entry = entries[idx]
        identity = str(idx)
        category = entry['category']
        item_kind = entry.get('itemKind', 'text')
        raw_label = entry.get('label') or f'{CATEGORY_LABELS.get(category, "Context")} item {idx + 1}'
        if bodies:
            label = _redact_label(redact, raw_label, max_len=240)
        else:
            label = f'{CATEGORY_LABELS.get(category, "Context")} item {idx + 1}'

        row = {
            'id': identity,
            'category': category,
            'itemKind': item_kind,
            'label': label,
            'tokens': None,
            'characters': entry.get('characters'),
            'bodyAvailable': False,
            'bodyUnavailableCode': entry.get('unavailableCode') or 'not_recorded',
            'method': 'unavailable',
        }
        if entry.get('bytes') is not None:
            row['bytes'] = entry['bytes']
        if entry.get('oversized'):
            row['oversized'] = True
        if bodies and entry.get('toolName'):
            row['toolName'] = _redact_label(redact, entry['toolName'], max_len=120)

        if 'structured' in entry:
            est_chars = entry.get('characters')
            if bodies and remaining_body_chars > 0 and remaining_body_bytes > 0:
                # Always redact under the full per-item limit so low remaining aggregate
                # budget never truncates the item and falsely understates/redacts it.
                safe_obj, limited = redact(entry['structured'], limit=MAX_ITEM_CHARS * 2)
                try:
                    encoded = json.dumps(safe_obj, ensure_ascii=False, allow_nan=False)
                    encoded_bytes = encoded.encode('utf-8')
                except (ValueError, TypeError, UnicodeEncodeError):
                    bounded = True
                    if isinstance(est_chars, int):
                        row.update(characters=est_chars, tokens=(est_chars + 3) // 4, method='local_heuristic')
                    row['bodyUnavailableCode'] = 'tool_args_unattributed'
                    items[idx] = row
                    continue
                if limited:
                    bounded = True
                    is_oversized = isinstance(est_chars, int) and est_chars > MAX_ITEM_CHARS
                    if isinstance(est_chars, int):
                        row.update(characters=est_chars, tokens=(est_chars + 3) // 4, method='local_heuristic')
                    row.update(oversized=is_oversized,
                               bodyUnavailableCode='item_size_bound' if is_oversized else 'tool_args_unattributed')
                else:
                    redacted = safe_obj != entry['structured']
                    item_too_big = len(encoded) > MAX_ITEM_CHARS or len(encoded_bytes) > MAX_ITEM_BYTES
                    fits_budget = len(encoded) <= remaining_body_chars and len(encoded_bytes) <= remaining_body_bytes
                    if not item_too_big and fits_budget:
                        remaining_body_chars -= len(encoded)
                        remaining_body_bytes -= len(encoded_bytes)
                        row.update(
                            characters=len(encoded),
                            tokens=(len(encoded) + 3) // 4,
                            method='sanitized_heuristic' if redacted else 'local_heuristic',
                            bodyAvailable=True,
                            bodyUnavailableCode=None,
                            redacted=redacted,
                            sha256=hashlib.sha256(encoded_bytes).hexdigest(),
                            bytes=len(encoded_bytes),
                        )
                        if redacted:
                            row['note'] = 'Redacted captured copy; hash and estimate describe this copy, not the original.'
                        texts[identity] = encoded
                    else:
                        bounded = True
                        row.update(
                            characters=len(encoded),
                            tokens=(len(encoded) + 3) // 4,
                            method='sanitized_heuristic' if redacted else 'local_heuristic',
                            redacted=redacted,
                            oversized=item_too_big,
                            bodyUnavailableCode='item_size_bound' if item_too_big else 'body_budget_bound',
                        )
            else:
                if isinstance(est_chars, int):
                    row.update(characters=est_chars, tokens=(est_chars + 3) // 4, method='local_heuristic')
                if bodies:
                    bounded = True
                    row['bodyUnavailableCode'] = 'body_budget_bound'
            items[idx] = row
            continue

        text = entry.get('text')
        if isinstance(text, str):
            length = len(text)
            if not bodies:
                if length > MAX_ITEM_CHARS:
                    bounded = True
                    row['oversized'] = True
                row.update(
                    characters=length,
                    tokens=(length + 3) // 4,
                    method='local_heuristic',
                    bodyUnavailableCode='item_size_bound' if length > MAX_ITEM_CHARS else 'not_recorded',
                )
            elif length > MAX_ITEM_CHARS:
                # Oversized item: preserve exact O(1) size metadata without storing body.
                bounded = True
                row.update(
                    characters=length,
                    tokens=(length + 3) // 4,
                    method='local_heuristic',
                    oversized=True,
                    bodyUnavailableCode='item_size_bound',
                )
            elif remaining_body_chars > 0 and remaining_body_bytes > 0:
                # Redact first, then compare finalized sanitized size against remaining
                # aggregate budget so redacted text that shrinks still fits.
                safe, limited = redact(text, limit=MAX_ITEM_CHARS + 64)
                try:
                    safe_bytes = safe.encode('utf-8')
                except UnicodeEncodeError:
                    bounded = True
                    row.update(
                        characters=length,
                        tokens=(length + 3) // 4,
                        method='local_heuristic',
                        bodyUnavailableCode='unsupported_message',
                    )
                    items[idx] = row
                    continue
                redacted = limited or safe != text
                item_too_big = limited or len(safe) > MAX_ITEM_CHARS or len(safe_bytes) > MAX_ITEM_BYTES
                fits_budget = len(safe) <= remaining_body_chars and len(safe_bytes) <= remaining_body_bytes
                if not item_too_big and fits_budget:
                    remaining_body_chars -= len(safe)
                    remaining_body_bytes -= len(safe_bytes)
                    row.update(
                        characters=len(safe),
                        tokens=(len(safe) + 3) // 4,
                        method='sanitized_heuristic' if redacted else 'local_heuristic',
                        bodyAvailable=True,
                        bodyUnavailableCode=None,
                        redacted=redacted,
                        sha256=hashlib.sha256(safe_bytes).hexdigest(),
                        bytes=len(safe_bytes),
                    )
                    texts[identity] = safe
                    source = entry.get('source')
                    if source:
                        row['sourceLabel'] = _redact_label(redact, source, max_len=600)
                        row['sourceLabelTruncated'] = len(source) > 600
                        row['sourceKind'] = 'captured wrapper label; not verified filesystem provenance'
                    if redacted:
                        row['note'] = 'Redacted captured copy; hash and estimate describe this copy, not the original.'
                else:
                    bounded = True
                    row.update(
                        characters=len(safe),
                        tokens=(len(safe) + 3) // 4,
                        method='sanitized_heuristic' if redacted else 'local_heuristic',
                        redacted=redacted,
                        oversized=item_too_big,
                        bodyUnavailableCode='item_size_bound' if item_too_big else 'body_budget_bound',
                    )
            else:
                bounded = True
                row.update(
                    characters=length,
                    tokens=(length + 3) // 4,
                    method='local_heuristic',
                    oversized=False,
                    bodyUnavailableCode='body_budget_bound',
                )
        elif item_kind == 'tool_call' and isinstance(entry.get('characters'), int):
            chars = entry['characters']
            row.update(characters=chars, tokens=(chars + 3) // 4, method='local_heuristic')
            if row.get('bodyUnavailableCode') in ('item_size_bound', 'body_budget_bound'):
                bounded = True
        elif item_kind == 'tool_def' and isinstance(entry.get('characters'), int):
            chars = entry['characters']
            row.update(characters=chars, tokens=(chars + 3) // 4, method='local_heuristic')
            bounded = True

        items[idx] = row

    categories = []
    for cat_id, cat_label in CATEGORIES:
        rows = [r for r in items if r['category'] == cat_id]
        categories.append({
            'id': cat_id,
            'label': cat_label,
            'items': len(rows),
            'tokens': sum(r['tokens'] for r in rows if r['tokens'] is not None),
            'unknownItems': sum(r['tokens'] is None for r in rows),
        })
    manifest = {
        'categories': categories,
        'items': items,
        'estimatedTextTokens': sum(c['tokens'] for c in categories),
        'method': METHOD,
        'coverage': 'partial' if bounded else 'inspectable_text',
        'bounded': bounded,
        'unscaled': 'Provider serialization, framing, media, opaque state, and omitted spans are outside this estimate.',
    }
    if omitted_stats is not None:
        manifest['omittedStats'] = omitted_stats
    return manifest, texts


def projection(request, *, bodies=False, work=None):
    """One bounded pass over the request's inspectable text, not saved history."""
    return finalize_projection(snapshot_request(request, bodies=bodies, work=work))


def budget_public(decision):
    """Allowlist an already obtained provider decision; never initiate a count."""
    if not isinstance(decision, dict):
        return {}
    result = {key: number(decision.get(key)) for key in
              ('estimated_input_tokens', 'input_limit_tokens', 'max_output_tokens', 'context_window_tokens')}
    if type(decision.get('input_limit_independent_of_output')) is bool:
        result['input_limit_independent_of_output'] = decision['input_limit_independent_of_output']
    measurement = decision.get('measurement')
    if isinstance(measurement, dict) and measurement.get('kind') == 'provider_count':
        count = number(measurement.get('input_tokens'))
        if count is not None:
            result['measurement'] = {'kind': 'provider_count', 'input_tokens': count}
    return result
