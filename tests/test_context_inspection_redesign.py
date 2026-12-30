"""Focused regression tests for Context Inspector capture redesign & privacy boundaries."""
import json
import time
from types import SimpleNamespace

from amplifier_core.message_models import (
    ChatRequest, ImageBlock, Message, RedactedThinkingBlock,
    TextBlock, ThinkingBlock, ToolCall, ToolCallBlock, ToolSpec,
)
from amplifier_web.context_inspection import (
    MAX_ITEM_CHARS, MAX_ITEMS, budget_public, projection,
)
from amplifier_web.context_inspection_adapter import ContextInspection
from amplifier_web.context_inspection_store import (
    InspectionStore, MAX_MANIFEST_BYTES, _compact_manifest_items,
)
from amplifier_web.execution_events import ExecutionEvents
from amplifier_web.surface_delivery import SurfaceProvider
from test_context_inspection import NoWorkDelivery, Provider, config


def test_system_context_file_skips_whitespace_fragments_and_splits_reminders():
    system = (
        '<context_file paths="@work:context/a.md">Alpha</context_file>\n\n'
        '<context_file paths="@work:context/b.md">Beta</context_file>\n\n'
        '<context_file paths="@work:context/c.md">Gamma</context_file>\n\n'
    )
    reminder = (
        '<system-reminders>\n'
        'Each <system-reminder source="..."> block below names where it came from.\n\n'
        '<system-reminder source="routing-matrix">\nActive: balanced\n</system-reminder>\n\n'
        '<system-reminder source="skills">\nSkill list\n</system-reminder>\n'
        '</system-reminders>'
    )
    req = ChatRequest(messages=[
        Message(role='system', content=system),
        Message(role='user', content=reminder, metadata={'ephemeral': True}),
        Message(role='user', content='Summary body', metadata={'source': 'context-managed'}),
        Message(role='tool', name='bash', tool_call_id='c1', content='{"output":{"returncode":0}}'),
    ])
    manifest, texts = projection(req, bodies=True)
    instr = [i for i in manifest['items'] if i['category'] == 'instructions']
    assert len(instr) == 3
    assert [i['label'] for i in instr] == ['@work:context/a.md', '@work:context/b.md', '@work:context/c.md']

    rems = [i for i in manifest['items'] if i['category'] == 'reminders']
    assert [i['label'] for i in rems] == ['Reminder · System guidance', 'Reminder · routing-matrix', 'Reminder · skills']
    assert not any(i['label'] == 'Reminder · ...' for i in rems)
    assert not any((texts.get(i['id']) or '').strip() in {'<system-reminders>', '</system-reminders>'} for i in rems)

    summ = [i for i in manifest['items'] if i['category'] == 'summary']
    assert len(summ) == 1 and summ[0]['label'] == 'Compacted summary'

    tools = [i for i in manifest['items'] if i['itemKind'] == 'tool_result']
    assert len(tools) == 1 and tools[0]['label'] == 'Tool · bash' and tools[0]['toolName'] == 'bash'


def test_tool_call_dedup_structural_redaction_and_typed_media_thinking():
    msg = Message(
        role='assistant',
        content=[
            ThinkingBlock(thinking='internal reasoning text'),
            RedactedThinkingBlock(data='opaque-encrypted-blob'),
            TextBlock(text='Running command.'),
            ToolCallBlock(id='call_1', name='bash', input={'command': 'echo hi', 'api_key': 'secret-12345'}),
        ],
        tool_calls=[
            ToolCall(id='call_1', name='bash', arguments={'command': 'echo hi', 'api_key': 'secret-12345'}),
            ToolCall(id='call_2', name='read_file', arguments={'path': 'README.md', 'client_secret': 'top-secret'}),
        ],
    )
    img_msg = Message(role='user', content=[
        TextBlock(text='Look at this screenshot'),
        ImageBlock(source={'type': 'base64', 'media_type': 'image/png', 'data': 'AAAA' * 100}),
    ])
    req = ChatRequest(
        messages=[msg, img_msg],
        tools=[ToolSpec(name='bash', description='Run shell', parameters={'type': 'object'})],
    )
    manifest, texts = projection(req, bodies=True)
    # Tool call call_1 must NOT be double-counted; call_2 from tool_calls is still included.
    calls = [i for i in manifest['items'] if i['itemKind'] == 'tool_call']
    assert len(calls) == 2
    assert [c['label'] for c in calls] == ['Tool call · bash', 'Tool call · read_file']
    joined_bodies = '\n'.join(texts.values())
    assert 'secret-12345' not in joined_bodies
    assert 'top-secret' not in joined_bodies
    assert 'internal reasoning text' not in joined_bodies
    assert 'opaque-encrypted-blob' not in joined_bodies
    assert 'AAAA' * 10 not in joined_bodies
    # Redacted tool call preserves sanitized token size.
    assert all(c['redacted'] is True and c['method'] == 'sanitized_heuristic' and c['tokens'] > 0 for c in calls)

    # Thinking & media stay metadata-only (no body, no billed text tokens).
    media = [i for i in manifest['items'] if i['category'] == 'media']
    assert len(media) == 3
    assert all(m['bodyAvailable'] is False and m['tokens'] is None for m in media)
    thinking = next(m for m in media if m['label'].startswith('Thinking'))
    assert thinking['characters'] == len('internal reasoning text')
    img = next(m for m in media if m['itemKind'] == 'image')
    assert img['label'] == 'Image · image/png' and img['bytes'] == 400

    # Tool definitions land in tooldefs, not mixed into media/tools.
    tdefs = [i for i in manifest['items'] if i['category'] == 'tooldefs']
    assert len(tdefs) == 1 and tdefs[0]['label'] == 'Tool · bash'


def test_malformed_non_object_deep_and_oversized_tool_calls_fail_closed():
    # Malformed JSON, non-object JSON, deeply nested JSON (RecursionError), and >120k dict args.
    deep_json = '[' * 2000 + '1' + ']' * 2000
    raw_secret_malformed = '{"api_key": "sk-proj-secret1234567890abcdef", broken'
    raw_secret_list = '[{"password": "super-secret-value"}]'
    big_dict = {'content': 'A' * (MAX_ITEM_CHARS + 50_000)}
    req = SimpleNamespace(
        messages=[
            SimpleNamespace(role='assistant', content=[], metadata={}, tool_calls=[
                {'id': 'c1', 'function': {'name': 'bad_json', 'arguments': raw_secret_malformed}},
                {'id': 'c2', 'function': {'name': 'list_json', 'arguments': raw_secret_list}},
                {'id': 'c3', 'function': {'name': 'deep_json', 'arguments': deep_json}},
                {'id': 'c4', 'name': 'write_file', 'arguments': big_dict},
            ]),
        ],
        tools=[],
    )
    manifest, texts = projection(req, bodies=True)
    assert texts == {}
    calls = manifest['items']
    assert len(calls) == 4
    # Malformed/non-object/deep JSON fail closed to metadata-only with zero leaked secrets.
    serialized = json.dumps(manifest)
    assert 'secret1234567890' not in serialized
    assert 'super-secret-value' not in serialized
    assert calls[0]['bodyAvailable'] is False and calls[0]['bodyUnavailableCode'] == 'tool_args_unattributed'
    assert calls[1]['bodyAvailable'] is False and calls[1]['bodyUnavailableCode'] == 'tool_args_unattributed'
    assert calls[2]['bodyAvailable'] is False and calls[2]['bodyUnavailableCode'] == 'tool_args_unattributed'
    # Oversized dict tool call preserves size estimate and sets oversized + bounded.
    assert calls[3]['bodyAvailable'] is False
    assert calls[3]['bodyUnavailableCode'] == 'item_size_bound'
    assert calls[3]['oversized'] is True
    assert calls[3]['tokens'] > 40_000
    assert manifest['bounded'] is True


def test_label_redaction_runs_before_truncation():
    secret = 'sk-proj-' + 'A' * 40
    # Place secret straddling the 240-char label truncation boundary.
    path_label = ('dir/' * 56) + secret + '/file.md'
    req = ChatRequest(messages=[
        Message(role='system', content=f'<context_file paths="{path_label}">Body</context_file>'),
    ])
    manifest, _ = projection(req, bodies=True)
    item = manifest['items'][0]
    assert 'sk-proj-' not in item['label']
    assert 'sk-proj-' not in item['sourceLabel']
    assert '[REDACTED]' in item['sourceLabel']


def test_recording_off_capture_and_revoked_consent_strip_all_content_fields(tmp_path):
    req = ChatRequest(
        messages=[
            Message(role='system', content='<context_file paths="/secret/path/AGENTS.md">Rules</context_file>'),
            Message(role='user', content='<system-reminder source="private-skill">secret</system-reminder>', metadata={'ephemeral': True}),
            Message(role='tool', name='secret_tool_name', tool_call_id='t1', content='tool body'),
            Message(role='user', content=[ImageBlock(source={'type': 'base64', 'media_type': 'image/webp', 'data': 'BBBB'})]),
        ],
        tools=[ToolSpec(name='secret_schema_tool', description='desc', parameters={'type': 'object'})],
    )
    leaks = ('AGENTS.md', 'private-skill', 'secret_tool_name', 'secret_schema_tool', 'image/webp', 'toolName', 'sourceLabel', 'sha256')
    # 1. Captured directly with bodies=False.
    off_manifest, off_texts = projection(req, bodies=False)
    assert off_texts == {}
    off_json = json.dumps(off_manifest)
    for leak in leaks:
        assert leak not in off_json
    assert all(not i['bodyAvailable'] for i in off_manifest['items'])

    # 2. Captured with bodies=True, then consent revoked at read time.
    store = InspectionStore(tmp_path / 'capture')
    manifest, texts = projection(req, bodies=True)
    store.begin({'callId': 'llm:1', 'startedAt': time.time(), 'phase': 'completed'}, manifest, texts)
    revoked = store.read(bodies=False)
    serialized = json.dumps(revoked['items'])
    for leak in leaks:
        assert leak not in serialized
    assert all(not i['bodyAvailable'] for i in revoked['items'])
    assert not any('_' in i['label'] for i in revoked['items'])


def test_visit_exhaustion_preserves_tooldefs_and_newest_tail_and_structured_omitted_stats():
    # Probe 1: 4,096 user messages + 10 tools must still preserve ALL tools AND the newest turn.
    messages = [Message(role='system', content='<context_file paths="sys.md">System</context_file>')]
    messages += [Message(role='user', content=f'turn-{i}') for i in range(4_096)]
    tools = [ToolSpec(name=f'tool_{i}', description='desc', parameters={'type': 'object'}) for i in range(10)]
    manifest, texts = projection(ChatRequest(messages=messages, tools=tools), bodies=True)
    assert manifest['bounded'] is True
    assert len(manifest['items']) == MAX_ITEMS
    assert sum(1 for i in manifest['items'] if i['category'] == 'tooldefs') == 10
    assert sum(1 for i in manifest['items'] if i['category'] == 'instructions') == 1
    assert any(texts.get(i['id']) == 'turn-4095' for i in manifest['items'])
    assert manifest['omittedStats']['complete'] is False

    # Probe 2: 2,049 identical tool calls must report real non-zero omittedStats.
    tc_msgs = [
        Message(role='assistant', content=[ToolCallBlock(id=f'c{i}', name='bash', input={'cmd': 'echo ok'})])
        for i in range(MAX_ITEMS + 1)
    ]
    tc_manifest, _ = projection(ChatRequest(messages=tc_msgs), bodies=True)
    assert tc_manifest['omittedStats']['items'] == 1
    assert tc_manifest['omittedStats']['characters'] > 0
    assert tc_manifest['omittedStats']['tokens'] > 0
    assert tc_manifest['omittedStats']['complete'] is True


async def test_anthropic_contradictory_default_window_rejected_and_independent_reserve_allowlisted(tmp_path):
    assert budget_public({'input_limit_tokens': 1_000_000, 'max_output_tokens': 128_000,
                          'input_limit_independent_of_output': True})['input_limit_independent_of_output'] is True
    assert 'input_limit_independent_of_output' not in budget_public({'input_limit_independent_of_output': 'yes'})

    home = tmp_path / 'home'
    config(home, recording=True)
    ctx = SimpleNamespace(config={'engine': 'boundary', 'token_meter': 'actual'})
    observer = ContextInspection(SimpleNamespace(get=lambda name: ctx), tmp_path / 'capture', home)
    events = ExecutionEvents('root', lambda row: None)
    events.context_inspectors['root'] = observer

    class Anthropic1MProvider(Provider):
        def get_info(self):
            return {'id': 'anthropic', 'defaults': {'model': 'claude-fable-5-2', 'context_window': 200_000}}

        async def request_budget(self, value, *, request_options=None, **kwargs):
            return {
                'estimated_input_tokens': 160_000,
                'input_limit_tokens': 1_000_000,
                'max_output_tokens': 128_000,
                'input_limit_independent_of_output': True,
                'measurement': {'kind': 'provider_count', 'input_tokens': 159_765},
            }

    surface = SurfaceProvider(events.instrument_provider('root', Anthropic1MProvider()), NoWorkDelivery())
    req = ChatRequest(model='claude-fable-5-2', messages=[Message(role='user', content='hi')])
    await surface.request_budget(req)
    await surface.complete(req)
    await observer.drain()

    header = observer.store.read(bodies=True)['selected']
    assert header['limits']['modelWindow'] is None
    assert header['limits']['requestInputAllowance'] == 1_000_000
    assert header['limits']['reservedOutput'] == 128_000
    assert 'configuredContextBudget' not in header['limits']
    assert 'compactionThreshold' not in header['limits']
    assert header['budget']['input_limit_independent_of_output'] is True
    assert header['limitEvidence']['modelWindow']['reasonCode'] == 'contradictory_provider_default'
    index_bytes = (observer.store.directory / 'index.json').stat().st_size
    assert index_bytes < 2_500


def test_batched_manifest_compaction_and_accurate_unavailable_reasons(tmp_path, monkeypatch):
    import amplifier_web.context_inspection_store as store_mod
    big_items = [
        {'id': str(i), 'category': 'conversation', 'label': 'x' * 200, 'tokens': 10, 'characters': 40,
         'sourceLabel': 'p' * 500, 'note': 'n' * 300}
        for i in range(2_500)
    ]
    payload = {
        'categories': [{'id': 'conversation', 'label': 'Conversation & results', 'items': len(big_items), 'tokens': 25_000, 'unknownItems': 0}],
        'items': big_items,
        'estimatedTextTokens': 25_000,
        'bounded': False,
        'coverage': 'inspectable_text',
    }
    compacted = _compact_manifest_items(payload)
    raw = json.dumps(compacted, ensure_ascii=False)
    assert len(raw.encode()) <= MAX_MANIFEST_BYTES
    assert compacted['bounded'] is True
    assert compacted['omittedStats']['items'] > 0

    # Second-pass compaction after attaching _span must rebuild .txt with zero orphaned bytes.
    store = InspectionStore(tmp_path / 'cap-orphan')
    mixed_items = []
    mixed_texts = {}
    for i in range(10):
        mixed_items.append({'id': str(i), 'category': 'conversation', 'itemKind': 'text',
                            'label': f'Msg {i}', 'tokens': 4, 'characters': 15,
                            'bodyAvailable': True, 'sha256': '0' * 64, 'method': 'local_heuristic'})
        mixed_texts[str(i)] = f'body-text-{i:05d}'
    for i in range(10, 20):
        mixed_items.append({'id': str(i), 'category': 'media', 'itemKind': 'thinking',
                            'label': f'Think {i}', 'tokens': None, 'characters': 100,
                            'bodyAvailable': False, 'bodyUnavailableCode': 'thinking_metadata_only',
                            'method': 'unavailable'})
    manifest_m = {
        'categories': [
            {'id': 'conversation', 'label': 'Conversation & results', 'items': 10, 'tokens': 40, 'unknownItems': 0},
            {'id': 'media', 'label': 'Thinking & media', 'items': 10, 'tokens': 0, 'unknownItems': 10},
        ],
        'items': mixed_items,
        'estimatedTextTokens': 40,
        'bounded': False,
        'coverage': 'inspectable_text',
    }
    base_size = len(json.dumps({**manifest_m, 'callId': 'llm:orphan', 'startedAt': 1.0, 'phase': 'completed'}).encode())
    # Set cap just above pre-span manifest size so adding _span triggers second-pass compaction.
    monkeypatch.setattr(store_mod, 'MAX_MANIFEST_BYTES', base_size + 40)
    store.begin({'callId': 'llm:orphan', 'startedAt': time.time(), 'phase': 'completed'}, manifest_m, mixed_texts)
    ident = store_mod.key('llm:orphan')
    saved_manifest = json.loads((store.directory / f'{ident}.json').read_text())
    saved_txt_bytes = (store.directory / f'{ident}.txt').read_bytes()
    expected_bytes = sum(len(mixed_texts[it['id']].encode()) for it in saved_manifest['items'] if it['id'] in mixed_texts)
    assert len(saved_txt_bytes) == expected_bytes

    # Verify direct store read() reports accurate reason from bodyUnavailableCode (not consent-off).
    monkeypatch.setattr(store_mod, 'MAX_MANIFEST_BYTES', MAX_MANIFEST_BYTES)
    store2 = InspectionStore(tmp_path / 'cap')
    req = ChatRequest(messages=[
        Message(role='user', content='A' * (MAX_ITEM_CHARS + 500)),
        Message(role='assistant', content=[ThinkingBlock(thinking='secret thought')]),
    ])
    manifest, texts = projection(req, bodies=True)
    store2.begin({'callId': 'llm:reasons', 'startedAt': time.time(), 'phase': 'completed'}, manifest, texts)
    oversized_read = store2.read(call_id='llm:reasons', item_id='0', bodies=True)
    thinking_read = store2.read(call_id='llm:reasons', item_id='1', bodies=True)
    assert 'size bound' in oversized_read['reason'].lower()
    assert 'consent' not in oversized_read['reason'].lower()
    assert 'metadata only' in thinking_read['reason'].lower()
    assert 'consent' not in thinking_read['reason'].lower()


def test_r2_hardening_tail_newest_first_scan_budget_strict_json_and_sanitized_budget(monkeypatch):
    import amplifier_web.context_inspection as ci

    # 1. Unsuccessful wrapper searches still charge scan_remaining (cannot scan 5M chars).
    work = {}
    big_sys = [Message(role='system', content='plain system text ' + 'x' * 99_982) for _ in range(50)]
    projection(ChatRequest(messages=big_sys), bodies=False, work=work)
    assert work['wrapperCharacters'] <= ci.MAX_TEXT_CHARS

    # 2. Multi-block tail regression: 300 messages x 6 blocks keeps ALL 300 messages,
    # and 256 x 6-block assistants + 1 final user message ALWAYS keeps the newest user message.
    m300 = [Message(role='user', content=[TextBlock(text=f'm{i}-b{b}') for b in range(6)]) for i in range(300)]
    man300, _ = projection(ChatRequest(messages=m300), bodies=False)
    assert man300.get('omittedStats') is None
    assert len(man300['items']) == 1_800

    m_tail = [Message(role='assistant', content=[TextBlock(text=f'a{i}-b{b}') for b in range(6)]) for i in range(1_200)]
    m_tail.append(Message(role='user', content='FINAL-USER-TURN'))
    man_tail, texts_tail = projection(ChatRequest(messages=m_tail), bodies=True)
    assert any(texts_tail.get(it['id']) == 'FINAL-USER-TURN' for it in man_tail['items'])

    # 3. Strict JSON & lone-surrogate & None arguments + ToolSpec(description=None).
    req_edge = SimpleNamespace(
        messages=[SimpleNamespace(role='assistant', content=[], metadata={}, tool_calls=[
            {'id': 'n1', 'name': 'f_none', 'arguments': None},
            {'id': 'n2', 'function': {'name': 'f_nan', 'arguments': '{"x": NaN}'}},
            {'id': 'n3', 'function': {'name': 'f_surr', 'arguments': '{"x": "\\ud800"}'}},
        ])],
        tools=[SimpleNamespace(name='t_nodesc', description=None, parameters={'type': 'object'})],
    )
    man_edge, texts_edge = projection(req_edge, bodies=True)
    t_calls = [i for i in man_edge['items'] if i['itemKind'] == 'tool_call']
    assert len(t_calls) == 3
    assert all(not c['bodyAvailable'] and c['bodyUnavailableCode'] == 'tool_args_unattributed' for c in t_calls)
    t_defs = [i for i in man_edge['items'] if i['category'] == 'tooldefs']
    assert len(t_defs) == 1 and t_defs[0]['bodyAvailable'] is True

    # 4. Sanitized text that shrinks below remaining_body_chars still fits; tool call
    # exceeding remaining_body_chars is NOT understated or falsely marked redacted.
    req_shrink = ChatRequest(messages=[
        Message(role='user', content='Authorization: Bearer ' + 'A' * 40),
        Message(role='user', content='abc'),
    ])
    # Newest turn ('abc', 3 chars) gets priority; 37 chars left; raw bearer message is 62 chars
    # but shrinks to 32 chars ('Authorization: Bearer [REDACTED]') so both fit!
    monkeypatch.setattr(ci, 'MAX_TEXT_CHARS', 40)
    man_shrink, texts_shrink = projection(req_shrink, bodies=True)
    assert len(texts_shrink) == 2

    monkeypatch.setattr(ci, 'MAX_TEXT_CHARS', 1_000)
    req_tc_budget = SimpleNamespace(
        messages=[
            SimpleNamespace(role='assistant', content=[], metadata={}, tool_calls=[
                {'id': 'big1', 'name': 'write_file', 'arguments': {'content': 'X' * 500}},
            ]),
            Message(role='user', content='Y' * 950),
        ],
        tools=[],
    )
    man_tcb, texts_tcb = projection(req_tc_budget, bodies=True)
    tc_row = next(i for i in man_tcb['items'] if i['itemKind'] == 'tool_call')
    assert tc_row['bodyAvailable'] is False
    assert tc_row['bodyUnavailableCode'] == 'body_budget_bound'
    assert tc_row['characters'] >= 500
    assert tc_row.get('redacted') is False
    assert tc_row.get('oversized') is False


def test_r3_hardening_short_block_heavy_tail_parse_budget_and_surrogate_labels(tmp_path, monkeypatch):
    import amplifier_web.context_inspection as ci

    # 1. Short, block-heavy history (<= 256 messages) still keeps the newest turn.
    msgs_short_heavy = [
        Message(role='assistant', content=[TextBlock(text=f'm{i}-b{b}') for b in range(36)])
        for i in range(240)
    ]
    msgs_short_heavy.append(Message(role='user', content='LATEST-SHORT-HEAVY-TURN'))
    man_sh, texts_sh = projection(ChatRequest(messages=msgs_short_heavy), bodies=True)
    assert any(texts_sh.get(it['id']) == 'LATEST-SHORT-HEAVY-TURN' for it in man_sh['items'])

    # 2. JSON string parse cost charges copy_budget even with bodies=False and distinguishes
    # body_budget_bound from item_size_bound (never marking a 2-char arg oversized).
    monkeypatch.setattr(ci, 'MAX_TEXT_CHARS', 100)
    six_calls = SimpleNamespace(
        messages=[SimpleNamespace(role='assistant', content=[], metadata={}, tool_calls=[
            {'id': f'p{i}', 'function': {'name': 'fn', 'arguments': '{"k":"' + 'a' * 80 + '"}'}}
            for i in range(6)
        ])],
        tools=[],
    )
    man_p, _ = projection(six_calls, bodies=False)
    # First call consumes 88 chars of 100 budget; remaining 5 fail closed with body_budget_bound (not oversized).
    assert man_p['items'][0]['bodyUnavailableCode'] == 'not_recorded'
    for row in man_p['items'][1:]:
        assert row['bodyUnavailableCode'] == 'body_budget_bound'
        assert not row.get('oversized')

    # 3. Lone surrogate in tool name / source label does not break UTF-8 manifest storage.
    monkeypatch.setattr(ci, 'MAX_TEXT_CHARS', 4_000_000)
    req_surr = SimpleNamespace(
        messages=[
            SimpleNamespace(role='system', content='<context_file paths="bad-\ud800-path.md">OK</context_file>', metadata={}),
            SimpleNamespace(role='assistant', content=[], metadata={}, tool_calls=[
                {'id': 's1', 'name': 'tool-\ud800-name', 'arguments': {'ok': 1}},
            ]),
        ],
        tools=[],
    )
    man_s, texts_s = projection(req_surr, bodies=True)
    store = InspectionStore(tmp_path / 'surr-store')
    store.begin({'callId': 'llm:surr', 'startedAt': time.time(), 'phase': 'completed'}, man_s, texts_s)
    read_back = store.read(call_id='llm:surr', bodies=True)
    assert len(read_back['items']) == 2
