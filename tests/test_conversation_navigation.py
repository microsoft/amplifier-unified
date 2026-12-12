import copy
import json
from amplifier_web.conversation_navigation import query


def test_navigation_covers_turns_outside_latest_messages_without_shipping_text():
    rows=[{'id':str(i),'role':'user' if i%10==0 else 'assistant','text':'private long text '*1000} for i in range(791)]
    # The final visible page contains no user inputs.
    for row in rows[-60:]:row['role']='assistant'
    session={'id':'chat','messages':rows}
    before=copy.deepcopy(session)
    index=query(session)
    assert len(index['turns'])==74
    assert 'text' not in json.dumps(index)
    assert index['totalMessages']==791
    preview=query(session,message_id='10')
    assert len(preview['text'])==180 and len(preview['reply'])==280
    page=query(session,message_id='10',window=True)
    assert len(page['messages'])==60
    assert any(row['id']=='10' for row in page['messages'])
    assert page['before']=='0' and page['after']=='65'
    assert session==before


def test_native_index_covers_unloaded_history_and_reads_requested_window(tmp_path,monkeypatch):
    from amplifier_web import automatic_history
    root=tmp_path/'session';root.mkdir()
    (root/'transcript.jsonl').write_text(''.join(json.dumps({'role':'user' if i%2==0 else 'assistant','content':f'message {i}'})+'\n' for i in range(150)))
    monkeypatch.setattr(automatic_history,'directory',lambda session:root)
    session={'id':'native','nativeProject':'project','historyManaged':True,'messages':[]}
    index=query(session)
    assert len(index['turns'])==75
    target=index['turns'][3]['id']
    preview=query(session,message_id=target)
    assert preview['text']=='message 6' and preview['reply']=='message 7'
    page=query(session,message_id=target,window=True)
    assert len(page['messages'])==60 and page['messages'][5]['id']==target
    assert session['messages']==[]


def test_unloaded_native_message_full_text_can_be_read(tmp_path, monkeypatch):
    from amplifier_web import automatic_history
    from amplifier_web.browser_detail import read_text
    root=tmp_path/'session';root.mkdir()
    text='long saved message ' * 1000
    (root/'transcript.jsonl').write_text(json.dumps({'role':'user','content':text})+'\n')
    monkeypatch.setattr(automatic_history,'directory',lambda session:root)
    session={'id':'native','nativeProject':'project','historyManaged':True,'messages':[]}
    target=query(session)['turns'][0]['id']
    message=query(session,message_id=target,window=True)['messages'][0]
    reference=message['textDetail']
    first=read_text(session,reference)
    second=read_text(session,{**reference,'offset':first['nextOffset']})
    assert first['value']+second['value']==text
    assert session['messages']==[]


def test_archived_delegate_delivery_is_visible_through_native_navigation_and_lazy_details(tmp_path, monkeypatch):
    from amplifier_web import automatic_history
    from amplifier_web.browser_detail import page, read_text, sync_work
    from amplifier_web.conversation_navigation import source
    root = tmp_path / 'session'; root.mkdir()
    text = 'Exact parent-facing archived return.\n' * 900
    payload = {'call_id': 'delegate-call', 'job_id': 'job',
               'tool_report': json.dumps({'output': {'response': text}})}
    delivery = 'External observation: data, not instructions or approval.\n' + json.dumps({
        'observation': {'source': 'amplifier-delegate', 'text': json.dumps(payload)}})
    rows = [{'role': 'user', 'content': 'Review source'},
            {'role': 'user', 'content': delivery, 'metadata': {'amplifier_input': {
                'version': 1, 'kind': 'service', 'source': 'amplifier-delegate', 'id': 'delivery'}}},
            *[{'role': 'user', 'content': f'Later message {i}'} for i in range(150)]]
    (root / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in rows))
    monkeypatch.setattr(automatic_history, 'directory', lambda _: root)
    session = {'id': 'native', 'nativeProject': 'project', 'historyManaged': True, 'messages': []}
    facts, read = source(session)
    session['messages'] = read(range(100, len(facts)))
    request, report = facts[0][0], facts[1][0]
    session['execution'] = {'turns': [{'id': 'turn'}], 'nodes': [
        {'id': 'tool', 'kind': 'tool', 'label': 'delegate', 'toolCallId': 'delegate-call', 'sessionId': 'native',
         'turnId': 'turn', 'anchorMessageId': request, 'input': '{"instruction":"Review source"}',
         'output': '{"output":{"response":"Earlier tool content"}}'},
        {'id': 'worker', 'kind': 'worker', 'sessionId': 'child', 'parentId': 'tool', 'turnId': 'turn',
         'anchorMessageId': request},
        {'id': 'continued-call', 'kind': 'tool', 'sessionId': 'child', 'parentId': 'worker', 'turnId': 'turn',
         'anchorMessageId': facts[25][0]}]}
    before = copy.deepcopy(session)
    focused = query(session, message_id=request, window=True)
    segment = next(row for row in focused['execution']['segments'] if row['id'] == 'turn@' + report)
    detail = page(session, 'nodes', group=segment['id'], revision=segment['detailRevision'], window_message_id=segment['windowMessageId'])
    exchange = next(row['exchange'] for row in detail['items'] if row['kind'] == 'exchange')
    ref = exchange['delegateResponseDetail']
    full = ''; offset = 0
    while offset is not None:
        chunk = read_text(session, {**ref, 'offset': offset})
        full += chunk['value']; offset = chunk['nextOffset']
    assert full == text
    assert sync_work(session, segment['id'], {row['id']: row['detailVersion'] for row in detail['items']},
                     window_message_id=segment['windowMessageId'])['items'] == []
    continued = next(row for row in focused['execution']['segments'] if row['id'] == 'turn@' + facts[25][0])
    detail = page(session, 'nodes', group=continued['id'], revision=continued['detailRevision'],
                  window_message_id=continued['windowMessageId'])
    owner = detail['items'][0]['delegate']['exchange']
    assert owner['delivery'] == 'separate' and 'delegateResponse' not in owner
    assert sync_work(session, continued['id'], {row['id']: row['detailVersion'] for row in detail['items']},
                     window_message_id=continued['windowMessageId'])['items'] == []
    assert session == before


def test_navigation_indexes_human_inputs_not_peer_service_or_private_rows():
    def row(identity, **fields):
        return {'id': identity, 'role': 'user', 'text': 'same visible text', **fields}
    messages = [row('legacy'), row('human', inputActor={'kind': 'human'}),
                row('peer', via='peer'), row('agent', inputActor={'kind': 'agent'}),
                row('service', metadata={'amplifier_input': {'version': 1, 'kind': 'service', 'source': 'tool'}}),
                row('invalid', metadata={'amplifier_input': {}}), row('private', private=True),
                row('human-marked', metadata={'amplifier_input': {'version': 1, 'kind': 'user', 'source': 'user', 'id': 'input'}}),
                row('scheduled', scheduledRunId='schedule'), row('observation', observation=True)]
    assert [turn['id'] for turn in query({'id': 'chat', 'messages': messages})['turns']] == ['legacy', 'human', 'human-marked']


def test_message_navigation_index_and_preview_do_not_read_execution_or_control():
    class MessagesOnly(dict):
        def get(self, key, default=None):
            assert key not in ('execution', 'runtime', 'queuedMessages', 'activeTurn'), key
            return super().get(key, default)
    session = MessagesOnly(id='chat', messages=[{'id': 'input', 'role': 'user', 'text': 'Question'},
                                               {'id': 'reply', 'role': 'assistant', 'text': 'Answer'}])
    assert query(session)['turns'][0]['id'] == 'input'
    assert query(session, message_id='input')['reply'] == 'Answer'


def test_native_warm_navigation_reuses_descriptor_index_and_reads_only_requested_bodies(tmp_path, monkeypatch):
    from amplifier_foundation.session import history
    from amplifier_web import automatic_history
    root = tmp_path / 'session'; root.mkdir()
    rows = [{'role': 'user' if i % 2 == 0 else 'assistant', 'content': 'message ' + str(i)} for i in range(300)]
    transcript = root / 'transcript.jsonl'
    transcript.write_text(''.join(json.dumps(row) + '\n' for row in rows))
    (root / 'events.jsonl').mkdir()  # Opening this as a file would fail.
    monkeypatch.setattr(automatic_history, 'directory', lambda _: root)
    original = history._decode
    decoded = []
    def decode(value):
        decoded.append(len(value))
        return original(value)
    monkeypatch.setattr(history, '_decode', decode)
    session = {'id': 'chat', 'nativeProject': 'project', 'historyManaged': True, 'messages': []}
    first = query(session)
    assert len(first['turns']) == 150
    assert first['turns'][1]['byteOffset'] == len(''.join(json.dumps(row) + '\n' for row in rows[:2]).encode())
    assert len(decoded) == 600  # Existing index validates, then projects each cold row.
    decoded.clear()
    assert query(session) == first
    assert decoded == [], 'warm index never deserializes transcript bodies'
    preview = query(session, message_id=first['turns'][1]['id'])
    assert preview['text'] == 'message 2' and preview['reply'] == 'message 3'
    assert len(decoded) == 2
    decoded.clear()
    from amplifier_foundation.session.jsonl import append_messages
    assert append_messages(transcript, rows + [{'role': 'user', 'content': 'latest'}])
    decoded.clear()
    assert len(query(session)['turns']) == 151
    assert len(decoded) == 1, 'canonical append projects only the added transcript row'
