import copy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from amplifier_web.event_log_view import EventIndex, EventLogView, event_path, read_field
from amplifier_web.browser_detail import page, read_text
from amplifier_web.session_projection import persist


def append(path, name, data, at=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        stream.write(json.dumps({'event': name, 'timestamp': at, 'data': {'session_id': 'native', **data}})+'\n')


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path/'shared'))
    session={'id':'app','runtimeSessionId':'native','workspace':str(tmp_path/'project'),
             'messages':[{'id':'user','role':'user','createdAt':1,'text':'Inspect it'}], 'workers':[]}
    return session, event_path(session,'native')


async def test_idle_refresh_skips_projection_but_detects_appends_replacements_and_live_changes(source, monkeypatch):
    session, path = source
    append(path, 'tool:pre', {'tool_call_id': 'one', 'tool_name': 'bash'})
    calls = []
    service = SimpleNamespace(_session=lambda _:session, lock=__import__('asyncio').Lock(), closed=False,
                              _publish=lambda **kwargs:calls.append('publish'))
    view = EventLogView(service)
    original = view.read
    def read(value):
        calls.append('read')
        return original(value)
    monkeypatch.setattr(view, 'read', read)
    await view.refresh('app')
    for _ in range(10):
        await view.refresh('app')
    assert calls.count('read') == 1
    # These fields change on every streamed token or worker progress report.
    # They have no role in mapping canonical events onto messages and turns.
    for number in range(10):
        session.update(streaming=f'Token {number}', recentActivityAt=number, draft=f'Draft {number}')
        session['workers'] = [{'id': 'child', 'sessionId': 'child', 'status': 'running',
                               'updatedAt': number, 'detail': f'Progress {number}'}]
        await view.refresh('app')
    assert calls.count('read') == 2  # New child discovered once.
    calls.clear()
    append(path, 'tool:post', {'tool_call_id': 'one', 'result': 'finished'}, 12)
    await view.refresh('app')
    assert calls.count('read') == 1
    assert session['execution']['nodes'][0]['output'] == 'finished'
    replacement = path.with_suffix('.replacement')
    append(replacement, 'tool:post', {'tool_call_id': 'two', 'result': 'replacement'}, 15)
    replacement.replace(path)
    await view.refresh('app')
    assert calls.count('read') == 2
    session['messages'].append({'id': 'later', 'role': 'user', 'text': 'Continue', 'createdAt': 20})
    await view.refresh('app')
    assert calls.count('read') == 3
    # Transcript changes can establish associations without an event append.
    (path.parent.parent / 'transcript.jsonl').write_text(json.dumps({'role': 'user', 'content': 'Inspect it'})+'\n')
    await view.refresh('app')
    assert calls.count('read') == 4
    await view.refresh('app')
    assert calls.count('read') == 4


def test_compact_projection_preserves_completed_joins_accounting_and_legacy_history(source):
    from amplifier_web.session_projection import ACCOUNTING_FIELDS
    session, path = source
    append(path, 'tool:pre', {'tool_call_id': 'delegate', 'tool_name': 'delegate'}, 10)
    append(path, 'delegate:agent_spawned', {'tool_call_id': 'delegate', 'sub_session_id': 'child', 'agent': 'helper'}, 11)
    append(event_path(session, 'child'), 'tool:post',
           {'session_id': 'child', 'tool_call_id': 'child-tool', 'tool_name': 'bash', 'result': 'done'}, 12)
    append(path, 'provider:request', {'id': 'model-call', 'kind': 'llm', 'sessionId': 'native',
           'provider': 'test', 'model': 'fixture', 'startedAt': 13, 'phase': 'running'}, 13)
    session['execution'] = EventLogView(None).read(session)
    tree = session['execution']
    tree['turns'] = [{'id': 'host-turn', 'phase': 'failed', 'startedAt': 1, 'endedAt': 25,
                      'anchorMessageId': 'user', 'inputId': 'input', 'error': 'Manager failed'}]
    tree['currentTurnId'] = 'host-turn'
    for node in tree['nodes']:
        node['turnId'] = 'host-turn'
        if node['kind'] == 'tool' and node.get('toolCallId') == 'delegate':
            node.update(id='stable-delegate', phase='interrupted', endedAt=20, liveObservation=True)
        elif node['kind'] == 'worker':
            node.update(parentId='stable-delegate', phase='cancelled', endedAt=21,
                        runId='worker-run', routing={'mode': 'explicit'}, parentProvider='parent-provider',
                        provider='worker-provider', model='worker-model')
        elif node['kind'] == 'llm':
            node.update(sessionId='app', rootSessionId='app', liveObservation=True, producerId='worker', revision=2,
                        phase='completed', endedAt=19, lifecycle='background', label='Session naming',
                        usage={'inputTokens': 5, 'outputTokens': 7, 'costUsd': .25},
                        assignmentId='assignment', assignmentRevision=3,
                        assignmentReservation={'tokens': 12})
            tree['retiredUsageNodes'] = [{key: copy.deepcopy(value) for key, value in node.items()
                                         if key in ACCOUNTING_FIELDS}]
    legacy = {'id': 'legacy-only', 'kind': 'tool', 'sessionId': 'native', 'turnId': 'host-turn',
              'phase': 'completed', 'startedAt': 2, 'endedAt': 3,
              'input': {'command': 'retained'}, 'output': {'old': ['saved body']},
              'customSavedField': {'must': 'survive'}}
    tree['nodes'].append(legacy)
    expected = EventLogView(None).read(copy.deepcopy(session))
    actual = EventLogView(None).read(copy.deepcopy(EventLogView.projection_input(session)))
    assert actual == expected
    by_id = {row['id']: row for row in actual['nodes']}
    assert by_id['stable-delegate']['phase'] == 'interrupted'
    worker = next(row for row in actual['nodes'] if row['kind'] == 'worker')
    assert worker['phase'] == 'cancelled' and worker['endedAt'] == 21
    assert worker['routing'] == {'mode': 'explicit'} and worker['runId'] == 'worker-run'
    assert by_id['model-call']['label'] == 'Session naming'
    assert by_id['model-call']['usage']['costUsd'] == .25
    assert by_id['model-call']['assignmentReservation'] == {'tokens': 12}
    assert {key: by_id['legacy-only'][key] for key in legacy} == legacy
    assert next(row for row in actual['turns'] if row['id'] == 'host-turn')['phase'] == 'failed'


async def test_refresh_does_not_copy_reconstructed_payloads_but_keeps_legacy_bodies(source):
    class DerivedBody(dict):
        def __deepcopy__(self, memo):
            raise AssertionError('Projection input traversed a reconstructed display body')
    session, path = source
    append(path, 'tool:post', {'tool_call_id': 'one', 'tool_name': 'bash', 'result': 'canonical'}, 12)
    session['execution'] = EventLogView(None).read(session)
    session['execution']['nodes'][0]['outputDetail'] = DerivedBody(large='display payload')
    session['execution']['plan'] = DerivedBody(large='derived plan')
    session['execution']['aggregateUsage'] = DerivedBody(large='derived totals')
    legacy = {'id': 'legacy', 'kind': 'tool', 'turnId': 'old', 'sessionId': 'native',
              'phase': 'completed', 'output': {'body': ['saved without canonical events']}}
    session['execution']['nodes'].append(legacy)
    service = SimpleNamespace(_session=lambda _: session, lock=__import__('asyncio').Lock(),
                              closed=False, _publish=lambda **kwargs: None)
    await EventLogView(service).refresh('app')
    rows = {row['id']: row for row in session['execution']['nodes']}
    assert rows['tool:native:one']['output'] == 'canonical'
    assert rows['legacy']['output'] == legacy['output']
    rows['legacy']['output']['body'].append('new')
    assert legacy['output']['body'] == ['saved without canonical events']


@pytest.mark.parametrize('change', ['completion', 'usage', 'legacy-body'])
async def test_compact_projection_rejects_live_changes_during_threaded_read(source, monkeypatch, change):
    import asyncio
    import threading
    session, path = source
    append(path, 'tool:pre', {'tool_call_id': 'one', 'tool_name': 'bash'}, 10)
    session['execution'] = EventLogView(None).read(session)
    session['execution']['nodes'].append({'id': 'legacy', 'kind': 'tool', 'turnId': 'old',
        'sessionId': 'native', 'output': {'text': 'before'}})
    published = []
    service = SimpleNamespace(_session=lambda _: session, lock=asyncio.Lock(), closed=False,
                              _publish=lambda **kwargs: published.append(True))
    view = EventLogView(service)
    entered, release = threading.Event(), threading.Event()
    original = view.read
    def delayed(detached):
        entered.set()
        assert release.wait(5)
        return original(detached)
    monkeypatch.setattr(view, 'read', delayed)
    task = asyncio.create_task(view.refresh('app'))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        tree = session['execution']
        if change == 'completion':
            tree['nodes'][0].update(phase='interrupted', endedAt=20)
        elif change == 'usage':
            tree['nodes'][0]['usage'] = {'costUsd': .5}
        else:
            tree['nodes'][1]['output']['text'] = 'after'
        release.set()
        await task
        assert session['execution'] is tree
        assert not published and 'app' not in view.projected
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('positions,expected', [
    ([0, 2, 4], 'message-1'),
    ([2, 0, 4], 'message-1'),  # Unsorted windows keep their presentation order.
    ([0, 2, 2, 4], 'message-2'),  # Last duplicate within the range wins.
    ([0, 4], 'message-0'),
])
def test_native_action_anchor_preserves_window_order(source, positions, expected):
    session, path = source
    session['messages'] = [{'id': f'message-{i}', 'nativeIndex': position,
                            'role': 'user' if position == 0 else 'assistant'}
                           for i, position in enumerate(positions)]
    index = EventIndex(path, 'native')
    index.nodes['tool'] = {'id': 'tool', 'kind': 'tool', 'label': 'bash',
                           'sessionId': 'native', 'eventOrder': 7,
                           'phase': 'completed', 'startedAt': 10, 'endedAt': 11}
    index.refresh = lambda: True
    index.associations = lambda _: {7: {'turn': 0, 'position': 3}}
    index.association_revision = (None, (None, None, None))
    view = EventLogView(None)
    view.indexes[str(path)] = index
    tree = view.read(session)
    assert tree['nodes'][0]['anchorMessageId'] == expected
    turn_anchor = next(row['id'] for row in session['messages'] if row['nativeIndex'] == 0)
    assert tree['turns'][0]['anchorMessageId'] == turn_anchor
    assert tree['turns'][0]['startedAt'] == 10
    assert tree['turns'][0]['endedAt'] == 11


def test_canonical_body_exact_unredacted_untruncated_and_never_written(source,tmp_path):
    session,path=source
    arguments={'command':'show fixture','token':'user-owned-fixture-token','reasoning':'a literal tool argument'}
    result={'success':True,'output':'full line\n'*20000}
    append(path,'tool:pre',{'tool_call_id':'one','tool_name':'bash','tool_input':arguments})
    append(path,'tool:post',{'tool_call_id':'one','tool_name':'bash','result':result},11)
    before=path.read_bytes();stamp=path.stat().st_mtime_ns
    view=EventLogView(None);session['execution']=view.read(session)
    node=session['execution']['nodes'][0]
    assert 'user-owned-fixture-token' in node['input'] and 'a literal tool argument' in node['input']
    assert len(node['output'])==512 and node['outputDetail']['length']>64000
    reference=page(session,'nodes')['items'][0]['outputDetail'];full='';offset=0
    while offset is not None:
        chunk=read_text(session,{**reference,'offset':offset});full+=chunk['value'];offset=chunk['nextOffset']
    assert json.loads(full)==result
    persist(tmp_path/'app',{'sessions':[session]}, {})
    saved=json.loads((path.parent.parent/'unified/view.json').read_text())
    assert not saved['execution']['nodes']
    assert 'user-owned-fixture-token' not in json.dumps(saved)
    assert path.read_bytes()==before and path.stat().st_mtime_ns==stamp
    assert '_eventFields' not in page(session,'nodes')['items'][0]


def test_partial_append_and_replacement_rebuild_only_index(source):
    session,path=source
    append(path,'tool:pre',{'tool_call_id':'one','tool_input':{'command':'one'}})
    index=EventIndex(path,'native');assert index.refresh();assert len(index.rows())==1
    with path.open('a') as stream:stream.write('{"event":"tool:post",')
    index.refresh();assert index.rows()[0]['phase']=='running'
    with path.open('a') as stream:stream.write('"timestamp":12,"data":{"session_id":"native","tool_call_id":"one","result":"ok"}}\n')
    index.refresh();assert index.rows()[0]['output']=='ok'
    old=index.rows()[0]['_eventFields']['output']
    replacement=path.with_suffix('.new');append(replacement,'tool:post',{'tool_call_id':'two','result':'new'})
    replacement.replace(path);index.refresh();assert [r['toolCallId'] for r in index.rows()]==['two']
    with pytest.raises(ValueError,match='changed'):read_field(old)


def test_model_response_count_and_duplicate_app_evidence(source):
    _,path=source
    append(path,'provider:request',{'kind':'llm','id':'stable-id','sessionId':'native','model':'fixture','startedAt':10,'phase':'running'},10)
    append(path,'llm:request',{'model':'fixture','provider':'test'},10.1)
    append(path,'llm:response',{'model':'fixture','provider':'test','duration_ms':900,'usage':{'input_tokens':4,'output_tokens':2}},11)
    append(path,'llm:response',{'kind':'llm','id':'stable-id','sessionId':'native','model':'fixture','startedAt':10,'endedAt':11.1,'phase':'completed','usage':{'inputTokens':4,'outputTokens':2,'totalTokens':6}},11.1)
    index=EventIndex(path,'native');index.refresh()
    assert [row['id'] for row in index.rows()]==['stable-id']


def test_parallel_model_responses_without_ids_are_not_guessed_or_double_counted(source):
    _,path=source
    for at in (10,10.1):append(path,'llm:request',{'model':'fixture'},at)
    for at in (12,13):append(path,'llm:response',{'model':'fixture','duration_ms':1000,'usage':{'output_tokens':1}},at)
    index=EventIndex(path,'native');index.refresh();rows=index.rows()
    assert len(rows)==2 and all(row['phase']=='completed' for row in rows)
    assert [row['startedAt'] for row in rows]==[11,12]


def test_child_tools_keep_call_identity_and_parent(source):
    session,path=source
    append(path,'tool:pre',{'tool_call_id':'delegate','tool_name':'delegate','tool_input':{'agent':'helper'}})
    append(path,'delegate:agent_spawned',{'tool_call_id':'delegate','sub_session_id':'child','agent':'helper'},11)
    child=event_path(session,'child')
    append(child,'tool:post',{'session_id':'child','tool_call_id':'one','tool_name':'bash','result':'done'},12)
    tree=EventLogView(None).read(session)
    tool=next(row for row in tree['nodes'] if row.get('toolCallId')=='one')
    worker=next(row for row in tree['nodes'] if row['kind']=='worker')
    assert tool['parentId']==worker['id'] and worker['parentId']=='tool:native:delegate'
    assert tool['turnId']==worker['turnId']


def test_log_overrides_legacy_truncated_copy_and_preserves_stable_node_id(source):
    session,path=source
    session['execution']={'nodes':[{'id':'tool:app:one','sessionId':'app','toolCallId':'one','kind':'tool','turnId':'turn','input':'old truncated'}],
                          'turns':[{'id':'turn','anchorMessageId':'user'}]}
    append(path,'tool:post',{'tool_call_id':'one','tool_input':{'command':'current'},'result':False})
    tree=EventLogView(None).read(session);node,=tree['nodes']
    assert node['id']=='tool:app:one' and node['output']=='false' and 'current' in node['input']
    assert node['turnId']=='turn'


def test_app_metadata_receipt_cannot_clear_native_result_and_retry_resets_it(source):
    _,path=source
    append(path,'tool:pre',{'tool_call_id':'one','tool_input':{'command':'first'}},10)
    append(path,'tool:post',{'tool_call_id':'one','result':'done'},11)
    append(path,'tool:pre',{'tool_call_id':'one','kind':'tool','id':'tool:native:one','phase':'running'},12)
    index=EventIndex(path,'native');index.refresh()
    assert index.rows()[0]['output']=='done' and index.rows()[0]['phase']=='completed'
    append(path,'tool:pre',{'tool_call_id':'one','tool_input':{'command':'retry'}},13)
    index.refresh();node,=index.rows()
    assert node['phase']=='running' and node['startedAt']==13
    assert 'output' not in node and 'output' not in node['_eventFields']


def test_undated_native_transcript_uses_exact_call_associations(source):
    session,path=source
    transcript=[{'role':'user','content':'Check this'},
                {'role':'assistant','content':'Checking the first file.'},
                {'role':'assistant','content':[{'type':'tool_use','id':'first','name':'read_file','input':{}}]},
                {'role':'tool','tool_call_id':'first','content':'first result'},
                {'role':'assistant','content':'Now the second file.'},
                {'role':'assistant','content':[{'type':'tool_use','id':'second','name':'read_file','input':{}}]},
                {'role':'tool','tool_call_id':'second','content':'second result'},
                {'role':'user','content':'Check this'}]
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in transcript))
    session['messages']=[{'id':str(i),'role':row['role'],'source':'native','nativeIndex':i,'createdAt':0,'timestampKnown':False,'text':row['content']}
                         for i,row in enumerate(transcript) if row['role'] in {'user','assistant'} and isinstance(row['content'],str)]
    for call,at in [('first',10),('second',11)]:
        append(path,'tool:pre',{'tool_call_id':call,'tool_input':{'path':call}},at)
        append(path,'tool:post',{'tool_call_id':call,'result':'done'},at+.5)
    tree=EventLogView(None).read(session);first,second=tree['nodes']
    assert first['turnId']==second['turnId']=='native-turn:0'
    assert first['anchorMessageId']=='1' and second['anchorMessageId']=='4'
    assert page({**session,'execution':tree},'nodes')['items'][1]['anchorMessageId']=='4'


@pytest.mark.parametrize('already_reconciled', [False, True])
@pytest.mark.parametrize('link', ['inputId', 'messageId', 'userMessageId'])
def test_native_association_keeps_live_input_turn_and_one_work_group(source, already_reconciled, link):
    session, path = source
    session.update(status='working', messages=[{'id':'user', 'role':'user', 'text':'Inspect it',
                                               'createdAt':1, 'nativeIndex':0, 'inputId':'input'}])
    transcript = [{'role':'user', 'content':'Inspect it'}]
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in transcript))
    append(path, 'prompt:submit', {'prompt':'Inspect it'}, 2)
    call = {'id':'model', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
            'turnId':'input', 'phase':'running', 'startedAt':10, 'liveObservation':True,
            'revision':1, 'producerId':'worker', 'model':'fixture', 'provider':'test'}
    append(path, 'provider:request', call, 10)
    host = {'id':'input', 'inputId':'input', 'anchorMessageId':'user', 'startedAt':2, 'phase':'running'}
    if link != 'inputId':
        session['messages'][0].pop('inputId')
        host[link] = 'user'
    session['execution'] = {'currentTurnId':'input', 'turns':[host], 'nodes':[dict(call)]}
    if already_reconciled:
        session['execution']['nodes'][0]['turnId'] = 'native-turn:user'
        session['execution']['turns'].append({'id':'native-turn:user', 'anchorMessageId':'user',
                                              'canonicalHistory':True, 'phase':'completed'})
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        node, = session['execution']['nodes']
        assert node['turnId'] == 'input'
        projected = page(session, 'nodes')
        assert [turn['id'] for turn in projected['turns']] == ['input']
        assert [segment['id'] for segment in projected['segments']] == ['input@user']
        assert projected['segments'][0]['phase'] == 'running'
    from amplifier_web.execution import ingest
    completed = {**call, 'phase':'completed', 'endedAt':12, 'revision':2,
                 'usage':{'totalTokens':42, 'costUsd':.01, 'costType':'reported'}}
    ingest(session, completed)
    append(path, 'llm:response', completed, 12)
    session['execution'] = view.read(session)
    assert page(session, 'nodes')['segments'][0]['phase'] == 'running'
    from amplifier_web.execution import finish
    session['status']='idle';finish(session)
    session['execution'] = view.read(session)
    assert page(session, 'nodes')['segments'][0]['phase'] == 'completed'
    assert page(session, 'nodes')['segments'][0]['aggregateUsage']['totalTokens'] == 42


def test_exact_inputs_keep_repeated_prompts_and_interim_work_separate(source):
    session, path = source
    transcript = [{'role':'user', 'content':'Again'},
                  {'role':'assistant', 'content':'First update'},
                  {'role':'assistant', 'content':[{'type':'tool_use', 'id':'one', 'name':'bash', 'input':{}}]},
                  {'role':'tool', 'tool_call_id':'one', 'content':'done'},
                  {'role':'assistant', 'content':'Second update'},
                  {'role':'assistant', 'content':[{'type':'tool_use', 'id':'two', 'name':'bash', 'input':{}}]},
                  {'role':'tool', 'tool_call_id':'two', 'content':'done'},
                  {'role':'user', 'content':'Again'},
                  {'role':'assistant', 'content':[{'type':'tool_use', 'id':'three', 'name':'bash', 'input':{}}]},
                  {'role':'tool', 'tool_call_id':'three', 'content':'done'}]
    session['messages'] = [{'id':str(i), 'role':row['role'], 'text':row['content'], 'nativeIndex':i,
                            'timestampKnown':False, **({'inputId':f'input-{i}'} if row['role']=='user' else {})}
                           for i, row in enumerate(transcript) if isinstance(row['content'], str) and row['role']!='tool']
    session['execution'] = {'turns':[{'id':f'input-{i}', 'inputId':f'input-{i}', 'anchorMessageId':str(i),
                                      'startedAt':1, 'phase':'running'} for i in (0, 7)], 'nodes':[]}
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in transcript))
    for at, call in enumerate(('one', 'two', 'three'), 10):
        append(path, 'tool:pre', {'tool_call_id':call, 'tool_input':{}}, at)
        append(path, 'tool:post', {'tool_call_id':call, 'result':'done'}, at+.5)
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        assert [node['turnId'] for node in session['execution']['nodes']] == ['input-0', 'input-0', 'input-7']
        projected = page(session, 'nodes')
        assert [segment['id'] for segment in projected['segments']] == ['input-0@1', 'input-0@4', 'input-7@7']
        assert len(projected['turns']) == 2


def test_shared_anchor_does_not_infer_an_input_turn(source):
    session, path = source
    session['messages'][0].update(nativeIndex=0)
    session['execution'] = {'turns':[{'id':f'voice:{i}', 'anchorMessageId':'user', 'phase':'completed'}
                                      for i in (1, 2)], 'nodes':[]}
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(json.dumps({'role':'user', 'content':'Inspect it'})+'\n'+
        json.dumps({'role':'assistant', 'content':[{'type':'tool_use', 'id':'one', 'name':'bash', 'input':{}}]})+'\n')
    append(path, 'tool:pre', {'tool_call_id':'one', 'tool_input':{}}, 10)
    append(path, 'tool:post', {'tool_call_id':'one', 'result':'done'}, 11)
    node, = EventLogView(None).read(session)['nodes']
    assert node['turnId'] == 'native-turn:user'


@pytest.mark.asyncio
async def test_background_reader_observes_external_append_without_runtime_capture(source):
    import asyncio
    session,path=source
    state={'sessions':[session],'selectedSessionId':session['id']};publications=[]
    service=SimpleNamespace(state=state,_state=state,clients=SimpleNamespace(records={}),closed=False,
                            queue_clients={'browser':None},queue_sessions={},
                            lock=asyncio.Lock(),_session=lambda identity:session,_publish=lambda **kwargs:publications.append(kwargs))
    view=EventLogView(service);view.start()
    try:
        append(path,'tool:post',{'tool_call_id':'external','tool_name':'bash','result':'from the CLI'})
        async with asyncio.timeout(3):
            while not session.get('execution',{}).get('nodes'):await asyncio.sleep(.02)
        assert session['execution']['nodes'][0]['output']=='from the CLI'
        assert publications == [{'session_ids': {'app'}, 'record_only': True, 'detail_only': True}]
        assert not list(path.parent.glob('*.index*'))
    finally:
        service.closed=True;await view.close()


def test_duplicate_model_telemetry_matches_once_after_admission_delay(source):
    _,path=source
    for i in range(2):
        append(path,'provider:request',{'kind':'llm','id':f'stable-{i}','sessionId':'native','model':'fixture','startedAt':1,'phase':'running'},1)
        append(path,'llm:request',{'request_id':str(i),'model':'fixture'},10+i/10)
    for i in range(2):
        append(path,'llm:response',{'request_id':str(i),'model':'fixture','usage':{'input_tokens':4,'output_tokens':2}},12+i/10)
        append(path,'llm:response',{'kind':'llm','id':f'stable-{i}','sessionId':'native','model':'fixture','startedAt':1,'endedAt':12.05+i/10,'phase':'completed','usage':{'inputTokens':4,'outputTokens':2}},12.05+i/10)
    index=EventIndex(path,'native');index.refresh()
    assert [row['id'] for row in index.rows()]==['stable-0','stable-1']


def test_completed_call_logged_under_app_alias_stays_single_after_reprojection(source):
    from amplifier_web.capacity import usage_snapshot
    session, native_path = source
    session['status'] = 'working'
    call = {'id':'host-call', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
            'turnId':'turn', 'producerId':'worker', 'revision':2, 'liveObservation':True,
            'provider':'test', 'model':'fixture', 'phase':'completed', 'startedAt':10,
            'endedAt':26.001, 'usage':{'inputTokens':3, 'outputTokens':465,
                'cacheWriteTokens':249877, 'totalTokens':468, 'costUsd':3.1467425, 'costType':'reported'}}
    session['execution'] = {'nodes':[dict(call)], 'turns':[{'id':'turn','anchorMessageId':'user'}]}
    # The host capture is stored under the app ID, while the resumed provider's
    # capture is under the original CLI ID. Both represent the same request.
    app_path = event_path(session, 'app')
    append(app_path, 'provider:request', {**call,'phase':'running','endedAt':None,'usage':{}}, 10)
    append(native_path, 'llm:request', {'request_id':'provider-call','provider':'test','model':'fixture'}, 11.1)
    append(native_path, 'llm:response', {'request_id':'provider-call','provider':'test','model':'fixture',
           'usage':{'input_tokens':3,'output_tokens':465,'cache_write_tokens':249877,'cost_usd':3.1467425}}, 26)
    original_capacity = usage_snapshot(session)
    view = EventLogView(None)
    for delayed in (True, False):
        if not delayed:append(app_path, 'llm:response', call, 26.002)
        for _ in range(3):
            session['execution'] = view.read(session)
            nodes = session['execution']['nodes']
            assert len(nodes) == 1
            assert nodes[0]['id'] == 'host-call'
            assert session['execution']['aggregateUsage']['costUsd'] == pytest.approx(3.1467425)
            assert usage_snapshot(session)['receipts'] == original_capacity['receipts']


def test_unfinished_historical_record_is_not_a_perpetually_running_call(source):
    session,path=source
    append(path,'tool:pre',{'tool_call_id':'one','tool_name':'bash','tool_input':{'command':'old'}})
    view=EventLogView(None);session['execution']=view.read(session)
    assert session['execution']['nodes'][0]['phase']=='recorded'
    session['status']='working'
    assert view.read(session)['nodes'][0]['phase']=='recorded'
    node=session['execution']['nodes'][0]
    node.update(liveObservation=True,phase='running')
    assert view.read(session)['nodes'][0]['phase']=='running'
    node.update(phase='interrupted',endedAt=12)
    assert view.read(session)['nodes'][0]['phase']=='interrupted'


@pytest.mark.parametrize('terminal', ['completed', 'interrupted'])
def test_observed_tool_stays_live_across_refreshes_and_prior_errors_remain_historical(source, terminal):
    from amplifier_web.execution import ingest
    session, path = source
    session['status'] = 'working'
    session['execution'] = {'turns': [{'id':'turn', 'phase':'running', 'anchorMessageId':'user'}], 'nodes': []}
    failed = {'id':'tool:native:failed', 'kind':'tool', 'toolCallId':'failed', 'sessionId':'native',
              'turnId':'turn', 'phase':'error', 'startedAt':10, 'endedAt':11, 'liveObservation':True}
    live = {'id':'tool:native:sleep', 'kind':'tool', 'toolCallId':'sleep', 'sessionId':'native',
            'turnId':'turn', 'phase':'running', 'startedAt':12, 'label':'bash', 'liveObservation':True}
    ingest(session, failed)
    ingest(session, live)
    append(path, 'tool:pre', {'tool_call_id':'failed', 'tool_name':'app_control'}, 10)
    append(path, 'tool:error', {'tool_call_id':'failed', 'error':'Earlier invalid arguments'}, 11)
    append(path, 'tool:pre', {'tool_call_id':'sleep', 'tool_name':'bash', 'tool_input':{'command':'sleep 60'}}, 12)
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        nodes = {row.get('toolCallId'): row for row in session['execution']['nodes']}
        assert nodes['sleep']['phase'] == 'running' and nodes['sleep']['liveObservation']
        assert nodes['failed']['phase'] == 'error'
        assert session['execution']['turns'][0]['phase'] == 'running'
        assert page(session, 'nodes')['segments'][0]['phase'] == 'running'
    ingest(session, {**live, 'phase':terminal, 'endedAt':20})
    from amplifier_web.execution import finish
    session['status']='idle';finish(session)
    for _ in range(2):
        session['execution'] = view.read(session)
        assert next(n for n in session['execution']['nodes'] if n.get('toolCallId') == 'sleep')['phase'] == terminal
        assert session['execution']['turns'][0]['phase'] == 'completed'
        assert page(session, 'nodes')['segments'][0]['phase'] == 'completed'
        assert next(n for n in session['execution']['nodes'] if n.get('toolCallId') == 'failed')['phase'] == 'error'


@pytest.mark.parametrize('status,observed', [('idle',True),('stopped',True),('error',True),('working',False)])
def test_tool_start_without_live_ownership_stays_recorded_after_repeated_projection(source, status, observed):
    session, path = source
    session['status'] = status
    session['execution'] = {'turns':[], 'nodes':[{'id':'tool:native:old', 'kind':'tool', 'toolCallId':'old',
        'sessionId':'native', 'phase':'running', 'startedAt':10, 'liveObservation':observed}]}
    append(path, 'tool:pre', {'tool_call_id':'old', 'tool_name':'bash'}, 10)
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        assert session['execution']['nodes'][0]['phase'] == 'recorded'


def test_live_completion_usage_survives_delayed_log_flush(source):
    session,path=source
    append(path,'provider:request',{'id':'stable','kind':'llm','sessionId':'native','phase':'running','startedAt':10},10)
    session['execution']={'turns':[{'id':'turn','anchorMessageId':'user'}],
        'nodes':[{'id':'stable','kind':'llm','sessionId':'native','phase':'completed','startedAt':10,'endedAt':12,
                  'turnId':'turn','liveObservation':True,'usage':{'totalTokens':120,'costUsd':.004,'costType':'reported'}}]}
    node,=EventLogView(None).read(session)['nodes']
    assert node['phase']=='completed' and node['endedAt']==12
    assert node['usage']['totalTokens']==120 and node['usage']['costUsd']==.004


@pytest.mark.parametrize('receipt_location', ['nodes', 'retiredUsageNodes'])
def test_completed_receipts_pair_before_delayed_app_log_flush(source, receipt_location):
    """Captured race: the last native response flushes before its app completion."""
    from amplifier_web.capacity import usage_snapshot
    session, path = source
    calls = []
    for identity, start, end, inputs, outputs, cost in (
        ('first', 1790114695.062343, 1790114703.596118, 25625, 401, .0110674),
        ('last', 1790114704.501729, 1790114708.916924, 26075, 185, .0090629),
    ):
        call = {'id':identity, 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
                'turnId':'turn', 'producerId':'worker', 'revision':2, 'liveObservation':True,
                'provider':'test', 'model':'fixture', 'phase':'completed',
                'startedAt':start, 'endedAt':end, 'usage':{'inputTokens':inputs,
                'outputTokens':outputs, 'totalTokens':inputs+outputs, 'costUsd':cost, 'costType':'reported'}}
        calls.append(call)
        append(path, 'llm:request', {'provider':'test', 'model':'fixture', 'raw':{'input':identity}}, start+.4)
        append(path, 'provider:request', {**call, 'sessionId':'native', 'phase':'running',
               'revision':1, 'endedAt':None, 'usage':{}}, start+.01)
        append(path, 'llm:response', {'provider':'test', 'model':'fixture', 'usage':{
               'input_tokens':inputs, 'output_tokens':outputs, 'cost_usd':cost}}, end-.003)
        if identity == 'first':
            append(path, 'llm:response', {**call, 'sessionId':'native'}, end+.001)
    session['execution'] = {'nodes':[], 'turns':[{'id':'turn', 'anchorMessageId':'user'}],
                            receipt_location:copy.deepcopy(calls)}
    original = session['execution']
    before = copy.deepcopy(original)
    original_log = path.read_bytes()
    original_capacity = usage_snapshot(session)
    view = EventLogView(None)
    for delayed in (True, False):
        if not delayed:
            append(path, 'llm:response', {**calls[-1], 'sessionId':'native'}, calls[-1]['endedAt']+.001)
        for _ in range(2):
            session['execution'] = view.read(session)
            tree = session['execution']
            assert [row['id'] for row in tree['nodes']] == ['first', 'last']
            assert tree['aggregateUsage']['calls'] == 2
            assert tree['aggregateUsage']['costUsd'] == pytest.approx(.0201303)
            assert tree['aggregateUsage']['totalTokens'] == 52286
            capacity = usage_snapshot(session)
            assert capacity['receipts'] == original_capacity['receipts']
            assert capacity['metrics'] == original_capacity['metrics']
            for node in tree['nodes']:
                assert node['requestDetail']['id'] == node['id']
                assert json.loads(read_text(session, {**node['requestDetail'], 'complete':'true'})['value']) == {'input':node['id']}
        if delayed:
            # Projection must not upgrade the cached native evidence in place.
            indexed = view.indexes[str(path)].nodes['last']
            assert indexed['phase'] == 'running' and indexed['endedAt'] is None
            assert indexed['usage'] == {} and path.read_bytes() == original_log
    assert original == before


def test_latest_accounting_pairing_keeps_parallel_calls_and_earlier_retry(source):
    from amplifier_web.capacity import usage_snapshot
    session, path = source
    calls = []
    for identity, end in [('one', 12.01), ('two', 12.11)]:
        call = {'id':identity, 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
                'producerId':'worker', 'revision':2, 'provider':'test', 'model':'fixture',
                'startedAt':9, 'endedAt':end, 'phase':'completed',
                'usage':{'inputTokens':4, 'outputTokens':2, 'totalTokens':6, 'costUsd':.01}}
        calls.append(call)
        append(path, 'provider:request', {**call, 'sessionId':'native', 'endedAt':None,
               'phase':'running', 'usage':{}}, 9)
    for request, end in [('retry', 11.5), ('one', 12), ('two', 12.1)]:
        append(path, 'llm:request', {'request_id':request, 'provider':'test', 'model':'fixture',
               'raw':{'input':request}}, 10)
        append(path, 'llm:response', {'request_id':request, 'provider':'test', 'model':'fixture',
               'status':'error' if request == 'retry' else 'ok', 'error':request+' details',
               'usage':{'input_tokens':4, 'output_tokens':2, 'cost_usd':.01}}, end)
    session['execution'] = {'nodes':[], 'turns':[], 'retiredUsageNodes':calls}
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        nodes = {node['id']:node for node in session['execution']['nodes']}
        assert set(nodes) == {'one', 'two', 'llm:native:retry'}
        for identity, request in [('one','one'), ('two','two'), ('llm:native:retry','retry')]:
            assert nodes[identity]['error'] == request+' details'
            assert json.loads(read_text(session, {**nodes[identity]['requestDetail'], 'complete':'true'})['value']) == {'input':request}
        assert session['execution']['aggregateUsage']['calls'] == 3
        assert session['execution']['aggregateUsage']['costUsd'] == pytest.approx(.03)
        assert usage_snapshot(session)['calls'] == 2
        assert usage_snapshot(session)['metrics']['costUsd']['value'] == pytest.approx(.02)


@pytest.mark.parametrize('field,value', [('rootSessionId','other'), ('sessionId','other'),
                                        ('id','other'), ('kind','worker')])
def test_model_pairing_does_not_borrow_unrelated_accounting(source, field, value):
    session, path = source
    call = {'id':'call', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
            'producerId':'worker', 'revision':2, 'provider':'test', 'model':'fixture',
            'startedAt':10, 'endedAt':12, 'phase':'completed',
            'usage':{'inputTokens':4, 'outputTokens':2, 'costUsd':.01}}
    append(path, 'provider:request', {**call, 'sessionId':'native', 'phase':'running',
           'endedAt':None, 'usage':{}}, 10)
    append(path, 'llm:request', {'request_id':'native-call', 'provider':'test', 'model':'fixture'}, 10.1)
    append(path, 'llm:response', {'request_id':'native-call', 'provider':'test', 'model':'fixture',
           'usage':{'input_tokens':4, 'output_tokens':2, 'cost_usd':.01}}, 12)
    session['execution'] = {'nodes':[], 'turns':[], 'retiredUsageNodes':[{**call, field:value}]}
    tree = EventLogView(None).read(session)
    assert {node['id'] for node in tree['nodes']} == {'call', 'llm:native:native-call'}
    node = next(node for node in tree['nodes'] if node['id'] == 'call')
    assert node['endedAt'] is None and node['usage'] == {}
    assert tree['aggregateUsage']['costUsd'] == pytest.approx(.01)


def test_native_model_keeps_observed_identity_across_repeated_reads(source):
    session,path=source
    append(path,'llm:request',{'model':'fixture'},10)
    append(path,'llm:response',{'model':'fixture','usage':{'input_tokens':4,'output_tokens':2}},12)
    session['execution']={'turns':[{'id':'turn','anchorMessageId':'user'}],
        'nodes':[{'id':'observed-stable-id','kind':'llm','sessionId':'native','model':'fixture','phase':'completed','startedAt':9.9,'endedAt':12.1,
                  'turnId':'turn','liveObservation':True,'usage':{'inputTokens':4,'outputTokens':2}}]}
    view=EventLogView(None)
    for _ in range(3):
        session['execution']=view.read(session)
        assert [row['id'] for row in session['execution']['nodes']]==['observed-stable-id']


def test_unmatched_legacy_history_is_preserved_when_log_is_incomplete(source,tmp_path):
    session,path=source
    legacy={'id':'legacy','kind':'tool','turnId':'old','input':'original saved input','output':'original saved result','phase':'completed'}
    session['execution']={'nodes':[legacy],'turns':[{'id':'old','anchorMessageId':'user'}]}
    append(path,'tool:post',{'tool_call_id':'new','result':'new log result'})
    session['execution']=EventLogView(None).read(session)
    persist(tmp_path/'app',{'sessions':[session]}, {})
    saved=json.loads((path.parent.parent/'unified/view.json').read_text())
    retained,=saved['execution']['nodes']
    assert retained['input']==legacy['input'] and retained['output']==legacy['output']


def test_model_request_is_lazy_complete_and_kept_with_stable_call(source, tmp_path):
    session, path = source
    raw = {'model':'fixture', 'instructions':'Owner request '*8000,
           'input':[{'role':'user','content':'Inspect the project'}], 'tools':[{'name':'read_file'}],
           'reasoning':{'effort':'high'}, 'max_output_tokens':1000}
    append(path, 'provider:request', {'kind':'llm','id':'stable-request','sessionId':'native',
           'model':'fixture','provider':'test','startedAt':9,'phase':'running'}, 9)
    append(path, 'llm:request', {'model':'fixture','provider':'test','raw':raw,'message_count':1}, 10)
    view = EventLogView(None)
    session['status'] = 'working'
    session['execution'] = view.read(session)
    node, = session['execution']['nodes']
    assert node['id'] == 'stable-request'
    assert 'request' not in node and node['requestInfo']['tool_count'] == 1
    assert node['requestInfo']['reasoning_effort'] == 'high'
    initial = page(session, 'nodes')['items'][0]
    assert len(json.dumps(initial)) < 2000 and 'Owner request' not in json.dumps(initial)
    assert '_eventFields' not in initial
    reference = initial['requestDetail']
    before = path.read_bytes()
    complete = read_text(session, {**reference, 'complete':'true'})
    assert json.loads(complete['value']) == raw and complete['nextOffset'] is None
    append(path, 'llm:response', {'model':'fixture','provider':'test','usage':{'input_tokens':5,'output_tokens':1}}, 12)
    append(path, 'llm:response', {'kind':'llm','id':'stable-request','sessionId':'native',
           'model':'fixture','provider':'test','startedAt':9,'endedAt':12.1,'phase':'completed',
           'usage':{'inputTokens':5,'outputTokens':1}}, 12.1)
    session['execution'] = view.read(session)
    node, = session['execution']['nodes']
    assert node['id'] == 'stable-request' and node['requestDetail']['id'] == node['id']
    assert json.loads(read_text(session,{**node['requestDetail'],'complete':'true'})['value']) == raw
    persist(tmp_path/'app', {'sessions':[session]}, {})
    saved = (path.parent.parent/'unified/view.json').read_text()
    assert 'Owner request' not in saved and 'requestDetail' not in saved
    assert path.read_bytes().startswith(before)


def test_raw_request_missing_is_not_fabricated_and_parallel_requests_not_misassigned(source):
    _, path = source
    append(path, 'llm:request', {'model':'fixture','message_count':7,'thinking_enabled':True}, 10)
    append(path, 'llm:response', {'model':'fixture','duration_ms':1000}, 11)
    index = EventIndex(path, 'native');index.refresh()
    node, = index.rows()
    assert node['requestInfo']['message_count'] == 7 and 'requestDetail' not in node
    for label, at in [('first',12),('second',12.1)]:
        append(path, 'llm:request', {'model':'parallel','raw':{'input':label}}, at)
    for at in (14,15):append(path,'llm:response',{'model':'parallel','duration_ms':1000},at)
    index.refresh()
    assert all('requestDetail' not in row for row in index.rows() if row.get('model') == 'parallel')


def test_raw_request_reference_detects_replaced_log(source):
    session, path = source
    append(path, 'llm:request', {'request_id':'request','model':'fixture','raw':{'input':'original'}}, 10)
    session['execution'] = EventLogView(None).read(session)
    reference = page(session,'nodes')['items'][0]['requestDetail']
    path.write_text(path.read_text().replace('original','replaced'))
    with pytest.raises(ValueError,match='changed'):
        read_text(session,{**reference,'complete':'true'})


def test_litellm_provider_emitted_request_is_available_without_reconstruction(source):
    session, path = source
    recorded = '{"model":"fixture","messages":["recorded input"]}...[truncated]'
    append(path, 'llm:request', {'request_id':'lite', 'provider':'litellm', 'model':'fixture',
        'raw_request':recorded, 'request_capture':{'redacted':True,'truncated':True,'limit_chars':1000000}}, 10)
    session['execution'] = EventLogView(None).read(session)
    node, = session['execution']['nodes']
    assert node['requestCapture'] == {'redacted':True,'truncated':True,'limit_chars':1000000}
    assert read_text(session, {**node['requestDetail'], 'complete':'true'})['value'] == recorded


def test_matching_model_names_on_different_providers_keep_own_request(source):
    _, path = source
    append(path,'provider:request',{'kind':'llm','id':'app','sessionId':'native','provider':'other','model':'shared','startedAt':10,'endedAt':12,'phase':'completed'},12)
    append(path,'llm:request',{'provider':'test','model':'shared','raw':{'input':'own request'}},10)
    append(path,'llm:response',{'provider':'test','model':'shared'},12)
    index=EventIndex(path,'native');index.refresh();rows=index.rows()
    assert len(rows)==2
    assert 'requestDetail' not in next(row for row in rows if row['id']=='app')
    assert next(row for row in rows if row.get('provider')=='test')['requestDetail']


@pytest.mark.parametrize('already_split', [False, True])
def test_delayed_transcript_link_and_live_completion_keep_model_and_tools_together(source, already_split):
    """A native refresh can precede both user-index reconciliation and a live receipt."""
    from amplifier_web.execution import ingest
    session, path = source
    session.update(status='working', messages=[
        {'id':'old-user', 'role':'user', 'text':'Again', 'nativeIndex':0, 'inputId':'old', 'createdAt':1},
        {'id':'answer', 'role':'assistant', 'text':'An answer', 'nativeIndex':1, 'createdAt':2},
        {'id':'new-user', 'role':'user', 'text':'Again', 'inputId':'new', 'createdAt':9}])
    transcript = [{'role':'user', 'content':'Again'}, {'role':'assistant', 'content':'An answer'},
                  {'role':'user', 'content':'Again'},
                  {'role':'assistant', 'content':[{'type':'tool_use', 'id':'one', 'name':'bash', 'input':{}}]},
                  {'role':'tool', 'tool_call_id':'one', 'content':'done'}]
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(''.join(json.dumps(row)+'\n' for row in transcript))
    call = {'id':'model', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app', 'turnId':'new',
            'phase':'running', 'startedAt':10, 'liveObservation':True, 'revision':1,
            'producerId':'worker', 'model':'fixture', 'provider':'test'}
    session['execution'] = {'currentTurnId':'new', 'turns':[
        {'id':'old', 'inputId':'old', 'anchorMessageId':'old-user', 'phase':'completed'},
        {'id':'new', 'inputId':'new', 'anchorMessageId':'new-user', 'phase':'running', 'startedAt':9}],
        'nodes':[dict(call)]}
    append(path, 'prompt:submit', {'prompt':'Again'}, 1)
    append(path, 'prompt:submit', {'prompt':'Again'}, 9)
    append(path, 'provider:request', call, 10)
    append(path, 'tool:pre', {'tool_call_id':'one', 'tool_input':{}}, 12.6)
    append(path, 'tool:post', {'tool_call_id':'one', 'result':'done'}, 13)
    if already_split:
        session['execution']['turns'].append({'id':'native-turn:2', 'canonicalHistory':True,
                                             'anchorMessageId':None, 'phase':'completed'})
        session['execution']['nodes'].append({'id':'tool:app:one', 'kind':'tool', 'sessionId':'app',
            'toolCallId':'one', 'turnId':'native-turn:2', 'canonicalHistory':True, 'phase':'completed'})
    view = EventLogView(None)
    session['execution'] = view.read(session)
    completed = {**call, 'phase':'completed', 'endedAt':12.6, 'revision':2,
                 'usage':{'totalTokens':42, 'costUsd':.01, 'costType':'reported'}}
    ingest(session, completed)
    from amplifier_web.execution import finish
    session['status']='idle';finish(session)
    for _ in range(3):
        projected = page(session, 'nodes')
        assert [segment['id'] for segment in projected['segments']] == ['new@new-user']
        segment, = projected['segments']
        assert segment['nodeCounts'] == {'models':1, 'tools':1}
        assert segment['startedAt'] == 10 and segment['endedAt'] == 13
        assert segment['aggregateUsage']['totalTokens'] == 42
        assert segment['aggregateUsage']['calls'] == 1
        assert {node['turnId'] for node in session['execution']['nodes']} == {'new'}
        session['execution'] = view.read(session)
    session['messages'][-1]['nativeIndex'] = 2
    session['execution'] = view.read(session)
    assert [segment['id'] for segment in page(session, 'nodes')['segments']] == ['new@new-user']


def test_native_association_does_not_merge_distinct_exact_host_calls(source):
    session, path = source
    session['messages'][0].update(nativeIndex=0)
    path.parent.parent.mkdir(parents=True)
    (path.parent.parent/'transcript.jsonl').write_text(json.dumps({'role':'user', 'content':'Inspect it'})+'\n')
    session['execution'] = {'turns':[{'id':key, 'anchorMessageId':'user', 'phase':'completed'}
                                    for key in ('voice:one','voice:two')], 'nodes':[]}
    append(path, 'prompt:submit', {'prompt':'Inspect it'}, 1)
    for at, key in enumerate(('voice:one','voice:two'), 10):
        append(path, 'provider:request', {'id':key+'-model', 'kind':'llm', 'sessionId':'native',
               'turnId':key, 'phase':'completed', 'startedAt':at, 'endedAt':at+.5}, at)
    append(path, 'tool:pre', {'tool_call_id':'ambiguous', 'tool_input':{}}, 12)
    append(path, 'tool:post', {'tool_call_id':'ambiguous', 'result':'done'}, 13)
    session['execution'] = EventLogView(None).read(session)
    assert [node['turnId'] for node in session['execution']['nodes']] == ['voice:one','voice:two','native-turn:user']


@pytest.mark.parametrize('late_host_log', [False, True])
@pytest.mark.parametrize('already_aliased', [False, True])
def test_provider_retry_attempts_keep_unique_ids_and_their_own_error_details(source, late_host_log, already_aliased):
    session, path = source
    host = {'id':'host-call', 'kind':'llm', 'sessionId':'native', 'turnId':'turn', 'provider':'test',
            'model':'fixture', 'startedAt':10, 'endedAt':11.51, 'phase':'error', 'liveObservation':True,
            'usage':{'inputTokens':4, 'outputTokens':2, 'totalTokens':6}}
    session['execution'] = {'turns':[{'id':'turn', 'anchorMessageId':'user', 'phase':'completed'}],
                            'nodes':[dict(host)]}
    def host_log():
        append(path, 'provider:request', {**host, 'phase':'running', 'endedAt':None}, 10)
        append(path, 'llm:error', host, 11.51)
    if not late_host_log:host_log()
    for request, at in [('first',11),('second',11.3)]:
        append(path, 'llm:request', {'request_id':request, 'provider':'test', 'model':'fixture',
               'raw':{'input':request+' request'}}, at)
        append(path, 'llm:response', {'request_id':request, 'provider':'test', 'model':'fixture',
               'status':'error', 'error':request+' failure', 'usage':{'input_tokens':4,'output_tokens':2}}, at+.2)
    if late_host_log:host_log()
    view = EventLogView(None)
    for iteration in range(3):
        session['execution'] = view.read(session)
        nodes = session['execution']['nodes']
        assert len(nodes) == len({node['id'] for node in nodes}) == 2
        by_id = {node['id']:node for node in nodes}
        assert set(by_id) == {'llm:native:first','host-call'}
        assert by_id['llm:native:first']['error'] == 'first failure'
        assert by_id['host-call']['error'] == 'second failure'
        for identity, request in [('llm:native:first','first'),('host-call','second')]:
            reference = by_id[identity]['requestDetail']
            assert reference['id'] == identity
            assert json.loads(read_text(session,{**reference,'complete':'true'})['value']) == {'input':request+' request'}
        assert session['execution']['aggregateUsage']['calls'] == 2
        assert session['execution']['aggregateUsage']['totalTokens'] == 12
        if already_aliased and iteration == 0:
            # Recover the old bad projection without rewriting any native log.
            by_id['llm:native:first']['id'] = 'host-call'


@pytest.mark.parametrize('phase', ['running', 'queued', 'retrying'])
def test_later_observed_member_reopens_only_its_own_turn_summary(source, phase):
    from amplifier_web.execution import ingest
    session, path = source
    session['status'] = 'working'
    session['execution'] = {'turns':[
        {'id':'finished', 'anchorMessageId':'user', 'phase':'completed', 'startedAt':1, 'endedAt':2},
        {'id':'continuing', 'anchorMessageId':'user', 'phase':'running', 'startedAt':10}], 'nodes':[]}
    for identity, turn, start, end in [('old','finished',1,2),('first','continuing',10,11)]:
        call = {'id':identity, 'kind':'llm', 'sessionId':'native', 'turnId':turn,
                'model':'fixture', 'startedAt':start, 'endedAt':end, 'phase':'completed'}
        append(path, 'llm:response', call, end)
    view = EventLogView(None)
    session['execution'] = view.read(session)
    assert session['execution']['turns'][1]['endedAt'] == 11
    later = {'id':'later', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app', 'turnId':'continuing',
             'model':'fixture', 'startedAt':12, 'phase':phase, 'liveObservation':True, 'revision':1}
    ingest(session, later)
    append(path, 'provider:request', later, 12)
    for _ in range(3):
        session['execution'] = view.read(session)
        finished, continuing = session['execution']['turns']
        assert finished['phase'] == 'completed' and finished['endedAt'] == 2
        assert continuing['phase'] == 'running' and 'endedAt' not in continuing
        assert continuing['startedAt'] == 10
        assert session['status'] == 'working'
    completed = {**later, 'phase':'completed', 'endedAt':15, 'revision':2}
    ingest(session, completed)
    append(path, 'llm:response', completed, 15)
    session['execution'] = view.read(session)
    assert session['execution']['turns'][1]['phase'] == 'completed'
    assert session['execution']['turns'][1]['endedAt'] == 15


@pytest.mark.parametrize('session_status,observed', [('working',False),('idle',True),('stopped',True),('error',True)])
def test_unfinished_history_does_not_reopen_a_terminal_turn(source, session_status, observed):
    session, path = source
    session['status'] = session_status
    earlier = {'id':'old', 'kind':'llm', 'sessionId':'native', 'turnId':'old-turn', 'model':'fixture',
               'startedAt':10, 'endedAt':11, 'phase':'completed'}
    orphan = {'id':'orphan', 'kind':'llm', 'sessionId':'native', 'turnId':'old-turn', 'model':'fixture',
              'startedAt':12, 'phase':'running', 'liveObservation':observed}
    session['execution'] = {'turns':[{'id':'old-turn', 'phase':'completed', 'endedAt':11}],
                            'nodes':[earlier, orphan]}
    append(path, 'llm:response', earlier, 11)
    append(path, 'provider:request', orphan, 12)
    session['execution'] = EventLogView(None).read(session)
    turn, = session['execution']['turns']
    assert turn['phase'] == 'completed' and turn['endedAt'] == 11
    assert session['execution']['nodes'][1]['phase'] == 'recorded'
    assert session['status'] == session_status


def test_current_admitted_turn_stays_running_between_calls_and_across_reads(source):
    session,path=source
    session.update(status='working',execution={'currentTurnId':'current','turns':[
        {'id':'old','phase':'completed','endedAt':3},
        {'id':'current','phase':'running','startedAt':10}], 'nodes':[]})
    append(path,'llm:response',{'id':'old-call','kind':'llm','turnId':'old','phase':'completed','startedAt':2,'endedAt':3},3)
    append(path,'llm:response',{'id':'current-call','kind':'llm','turnId':'current','phase':'completed','startedAt':10,'endedAt':11},11)
    view=EventLogView(None)
    for _ in range(3):
        session['execution']=view.read(session)
        old,current=session['execution']['turns']
        assert old['phase']=='completed' and old['endedAt']==3
        assert current['phase']=='running' and 'endedAt' not in current
    from amplifier_web.execution import finish
    session['status']='idle';finish(session)
    session['execution']=view.read(session)
    assert session['execution']['turns'][1]['phase']=='completed'


def test_background_naming_cannot_reopen_completed_turn_on_restart(source):
    from amplifier_web.execution import ingest, interrupt_unfinished
    session, path = source
    session.update(status='idle', execution={'currentTurnId':'finished', 'turns':[
        {'id':'finished', 'phase':'completed', 'startedAt':10, 'endedAt':11}], 'nodes':[]})
    completed = {'id':'answer', 'kind':'llm', 'sessionId':'native', 'turnId':'finished',
                 'model':'fixture', 'phase':'completed', 'startedAt':10, 'endedAt':11}
    naming = {'id':'naming', 'kind':'llm', 'sessionId':'app', 'rootSessionId':'app',
              'turnId':'finished', 'model':'fixture', 'phase':'running', 'startedAt':12,
              'label':'Session naming', 'purpose':'session-naming',
              'lifecycle':'background', 'liveObservation':True, 'revision':1}
    append(path, 'llm:response', completed, 11)
    ingest(session, naming)
    append(path, 'provider:request', naming, 12)
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        turn, = session['execution']['turns']
        assert turn['phase'] == 'completed' and turn['endedAt'] == 11
        assert next(row for row in session['execution']['nodes'] if row['id'] == 'naming')['phase'] == 'running'
        assert session['execution']['aggregateUsage']['calls'] == 2
        assert interrupt_unfinished(session) is False
        assert session['status'] == 'idle' and not session.get('error')
    settled = {**naming, 'phase':'completed', 'endedAt':20, 'revision':2}
    ingest(session, settled)
    append(path, 'llm:response', settled, 20)
    session['execution'] = view.read(session)
    turn, = session['execution']['turns']
    assert turn['phase'] == 'completed' and turn['endedAt'] == 11
    assert session['execution']['aggregateUsage']['calls'] == 2


@pytest.mark.parametrize('phase', ['error','failed','cancelled','interrupted','stopped'])
def test_host_terminal_outcome_survives_successful_calls_and_native_reconciliation(source, phase):
    session,path=source
    session.update(status=phase,execution={'currentTurnId':'failed','turns':[
        {'id':'failed','phase':phase,'startedAt':1,'endedAt':15}], 'nodes':[]})
    append(path,'llm:response',{'id':'successful-call','kind':'llm','turnId':'failed','phase':'completed','startedAt':1,'endedAt':10},10)
    view=EventLogView(None)
    for _ in range(3):
        session['execution']=view.read(session)
        assert session['execution']['turns'][0]['phase']==phase
        assert session['execution']['turns'][0]['endedAt']==15
        assert session['execution']['nodes'][0]['phase']=='completed'


async def test_exact_detached_input_repairs_old_completed_projection_and_refresh_cache(source):
    from amplifier_web.browser_detail import project
    session,path=source
    session.update(status='stopped',execution={'currentTurnId':'target','turns':[
        {'id':'earlier','inputId':'earlier','phase':'completed','startedAt':1,'endedAt':3},
        {'id':'target','inputId':'target','phase':'completed','startedAt':5,'endedAt':10}], 'nodes':[]})
    append(path,'llm:response',{'id':'call','kind':'llm','turnId':'target','phase':'completed','startedAt':5,'endedAt':10},10)
    service=SimpleNamespace(_session=lambda _:session, lock=__import__('asyncio').Lock(), closed=False,
                            _publish=lambda **kwargs:None)
    view=EventLogView(service)
    await view.refresh('app')
    assert session['execution']['turns'][1]['phase']=='completed', 'chat status alone is insufficient'
    session['generations']=[{'event':'generation.detached','sessionId':'app','rootSessionId':'app',
        'generation_id':'owned-generation','input_ids':['target'],'accepted_input_ids':[],
        'at':15, 'text':'must not enter the projection input'}]
    # No event file change: the retained exact-input receipt itself invalidates
    # the projection cache, and survives the process reader's input boundary.
    snapshot=view.projection_input(session)
    assert 'text' not in snapshot['generations'][0]
    assert EventLogView(None).read(snapshot)['turns'][1]['phase']=='interrupted'
    for _ in range(3):
        await view.refresh('app')
        turns=session['execution']['turns']
        assert [(t['phase'],t['endedAt']) for t in turns]==[('completed',3),('interrupted',15)]
        assert session['execution']['nodes'][0]['phase']=='completed'
        assert project(session)['execution']['segments'][-1]['phase']=='interrupted'


def test_stop_preserves_host_turn_after_late_successful_call_without_relabeling_other_turns(source):
    from amplifier_web.execution import ensure_turn, finish, ingest
    session,path=source
    session['status']='working'
    ensure_turn(session,'earlier')
    finish(session)
    ensure_turn(session,'target')
    ingest(session,{'id':'effect','kind':'tool','turnId':'target','sessionId':'app',
                    'rootSessionId':'app','phase':'running','startedAt':5})
    session['status']='stopped'
    finish(session,'stopped')
    ended=session['execution']['turns'][-1]['endedAt']
    append(path,'llm:response',{'id':'late','kind':'llm','turnId':'target',
        'phase':'completed','startedAt':5,'endedAt':ended+1},ended+1)
    for _ in range(3):
        session['execution']=EventLogView(None).read(session)
        assert [turn['phase'] for turn in session['execution']['turns']]==['completed','stopped']
        assert session['execution']['turns'][-1]['endedAt']==ended
        assert next(node for node in session['execution']['nodes'] if node['id']=='late')['phase']=='completed'


@pytest.mark.parametrize('outcome', ['generation.detached', 'generation.failed'])
@pytest.mark.parametrize('retained_old_start', [True, False])
def test_explicit_retry_with_same_input_supersedes_older_generation_in_process_projection(source, outcome, retained_old_start):
    session,path=source
    def receipt(kind, generation, **fields):
        return {'event':kind,'generation_id':generation,'sessionId':'app','rootSessionId':'app',**fields}
    old=receipt(outcome,'old',input_ids=['target'],at=15)
    old_history=[receipt('generation.started','old',initial_input_id='target',at=1), old] if retained_old_start else []
    session.update(status='working',generations=[*old_history,
        receipt('generation.started','retry',initial_input_id='target',at=20)],
        execution={'currentTurnId':'target','turns':[
            {'id':'target','inputId':'target','phase':'running','startedAt':20,'retriedAt':20}], 'nodes':[]})
    append(path,'llm:response',{'id':'call','kind':'llm','turnId':'target',
        'phase':'completed','startedAt':21,'endedAt':25},25)
    view=EventLogView(None)
    assert view.read(view.projection_input(session))['turns'][0]['phase']=='running'
    session['generations'].extend([
        receipt('generation.finished','retry',input_ids=['target'],at=30),
        {**old,'at':31}])  # A delayed older-generation receipt has no authority.
    session['status']='idle'
    session['execution']['turns'][0].update(phase='completed',endedAt=30)
    for _ in range(3):
        session['execution']=view.read(view.projection_input(session))
        assert session['execution']['turns'][0]['phase']=='completed'
        assert session['execution']['turns'][0]['endedAt']>=25


def test_failed_generation_keeps_precedence_over_same_generation_finish(source):
    from amplifier_web.execution import generation_turns
    session,_=source
    session.update(execution={'turns':[{'id':'target','phase':'completed'}]},generations=[
        {'event':kind,'generation_id':'same','sessionId':'app','rootSessionId':'app','input_ids':['target']}
        for kind in ('generation.failed','generation.finished','generation.detached')])
    assert generation_turns(session)[0]['phase']=='error'


@pytest.mark.parametrize("host_log", ["native", "app"])
def test_resumed_alias_logs_merge_host_and_provider_after_display_retirement(source, host_log):
    session, native_path = source
    session['status'] = 'idle'
    call = {'id': 'host-call', 'kind': 'llm', 'sessionId': 'app', 'rootSessionId': 'native',
            'turnId': 'turn', 'producerId': 'worker', 'revision': 2,
            'provider': 'test', 'model': 'fixture', 'phase': 'completed', 'startedAt': 10,
            'endedAt': 26.001, 'usage': {'inputTokens': 3, 'outputTokens': 465, 'costUsd': 3.14}}
    session['execution'] = {'nodes': [], 'turns': [{'id': 'turn', 'anchorMessageId': 'user'}],
                            'retiredUsageNodes': [call]}
    path = event_path(session, host_log)
    append(path, 'provider:request', {**call, 'phase': 'running', 'endedAt': None, 'usage': {}}, 10)
    append(native_path, 'llm:request', {'request_id': 'provider-call', 'provider': 'test', 'model': 'fixture',
                                     'message_count': 699}, 11.1)
    append(native_path, 'llm:response', {'request_id': 'provider-call', 'provider': 'test', 'model': 'fixture',
           'usage': {'input_tokens': 3, 'output_tokens': 465, 'cost_usd': 3.14}}, 26)
    append(path, 'llm:response', call, 26.002)
    view = EventLogView(None)
    for _ in range(3):
        session['execution'] = view.read(session)
        nodes = session['execution']['nodes']
        assert len(nodes) == 1
        assert nodes[0]['id'] == 'host-call'
        assert nodes[0]['requestInfo']['message_count'] == 699
        assert session['execution']['aggregateUsage']['costUsd'] == pytest.approx(3.14)
        assert session['execution']['retiredUsageNodes'] == [call]


def test_resumed_root_alias_pairing_keeps_identical_child_call_separate(source):
    session, native_path = source
    session['workers'] = [{'id': 'child', 'sessionId': 'child', 'status': 'idle'}]
    call = {'id': 'host-call', 'kind': 'llm', 'sessionId': 'app',
            'provider': 'test', 'model': 'fixture', 'phase': 'completed', 'startedAt': 10,
            'endedAt': 26.001, 'usage': {'inputTokens': 3, 'outputTokens': 465, 'costUsd': 3.14}}
    append(native_path, 'llm:response', call, 26.002)
    for identity in ('native', 'child'):
        path = event_path(session, identity)
        append(path, 'llm:request', {'session_id': identity, 'request_id': 'provider-call',
                                   'provider': 'test', 'model': 'fixture'}, 11.1)
        append(path, 'llm:response', {'session_id': identity, 'request_id': 'provider-call',
               'provider': 'test', 'model': 'fixture',
               'usage': {'input_tokens': 3, 'output_tokens': 465, 'cost_usd': 3.14}}, 26)
    tree = EventLogView(None).read(session)
    assert {row['id'] for row in tree['nodes']} == {'host-call', 'llm:child:provider-call'}
    assert tree['aggregateUsage']['costUsd'] == pytest.approx(6.28)
    assert tree['retiredUsageNodes'] == []


def test_retired_child_receipts_keep_host_turn_across_restart_and_native_steering(source, tmp_path):
    """Recovered observations must not move six admitted children into new turns."""
    from amplifier_web.execution import rollup
    from amplifier_web.session_projection import accounting_projection
    session, path = source
    session['status'] = 'stopped'
    session['messages'][0].update(nativeIndex=0, inputId='host')
    session['execution'] = {'nodes': [], 'turns': [
        {'id': 'host', 'inputId': 'host', 'anchorMessageId': 'user', 'phase': 'completed'}],
        'currentTurnId': 'host', 'retiredUsageNodes': []}
    records = session['execution']['retiredUsageNodes']
    transcript = [{'role': 'user', 'content': 'Inspect it'}]
    root_call = {'id': 'root-call', 'kind': 'llm', 'sessionId': 'app', 'rootSessionId': 'app',
        'turnId': 'host', 'producerId': 'worker', 'revision': 2, 'model': 'fixture',
        'provider': 'test', 'startedAt': 2, 'endedAt': 3, 'phase': 'completed',
        'usage': {'inputTokens': 84, 'outputTokens': 1, 'costUsd': 28.1, 'costType': 'reported'}}
    records.append(root_call)
    append(path, 'execution:node', root_call, 3)
    for i in range(6):
        child, tool = f'child-{i}', f'delegate-{i}'
        if i:
            transcript.append({'role': 'user', 'content': f'External recovered work observation {i}'})
        transcript.extend([
            {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': tool, 'name': 'delegate', 'input': {}}]},
            {'role': 'tool', 'tool_call_id': tool, 'content': 'Worker completed'}])
        append(path, 'tool:pre', {'tool_call_id': tool, 'tool_name': 'delegate'}, 10 + i * 10)
        append(path, 'delegate:agent_spawned', {'tool_call_id': tool, 'sub_session_id': child}, 11 + i * 10)
        append(path, 'tool:post', {'tool_call_id': tool, 'result': 'Worker completed'}, 19 + i * 10)
        worker = {'id': 'worker:' + child, 'kind': 'worker', 'sessionId': child, 'rootSessionId': 'app',
            'parentId': 'tool:native:' + tool, 'turnId': 'host', 'phase': 'completed', 'revision': 2,
            'producerId': 'worker', 'startedAt': 11 + i * 10, 'endedAt': 18 + i * 10}
        call = {**root_call, 'id': 'call-' + child, 'sessionId': child, 'parentId': worker['id'],
            'startedAt': 12 + i * 10, 'endedAt': 18 + i * 10,
            'usage': {'inputTokens': i + 1, 'outputTokens': 1, 'costUsd': i + .1, 'costType': 'reported'}}
        records.extend([worker, call])
        append(event_path(session, child), 'execution:node', {**call, 'session_id': child}, 18 + i * 10)
    (path.parent.parent / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in transcript))
    expected = rollup([r for r in records if r['kind'] == 'llm'])
    unchanged = copy.deepcopy(records)
    canonical = {file: file.read_bytes() for file in path.parent.parent.parent.rglob('*.jsonl')}
    for _ in range(3):
        session['execution'] = EventLogView(None).read(session)
        host = next(t for t in session['execution']['turns'] if t['id'] == 'host')
        assert host['aggregateUsage'] == expected
        assert session['execution']['aggregateUsage'] == expected
        assert accounting_projection(session['execution']) == unchanged
        assert [segment['id'] for segment in page(session, 'nodes')['segments']] == ['host@user']
        persist(tmp_path / 'app', {'sessions': [session]}, {})
        session = json.loads((path.parent.parent / 'unified/view.json').read_text())
    assert all(file.read_bytes() == content for file, content in canonical.items())


@pytest.mark.parametrize('worker_root', ['app', 'another-root'])
def test_worker_accounting_turn_requires_current_root_binding(source, worker_root):
    session, path = source
    session['messages'] = [
        {'id': 'user', 'role': 'user', 'text': 'First', 'createdAt': 1, 'nativeIndex': 0, 'inputId': 'first'},
        {'id': 'later', 'role': 'user', 'text': 'Recovered observation', 'createdAt': 5, 'nativeIndex': 1}]
    session['execution'] = {'nodes': [], 'turns': [{'id': 'first', 'inputId': 'first', 'anchorMessageId': 'user'}],
        'retiredUsageNodes': [{'id': 'worker:child', 'kind': 'worker', 'sessionId': 'child',
            'rootSessionId': worker_root, 'turnId': 'first', 'parentId': 'tool:native:delegate'}]}
    append(path, 'tool:pre', {'tool_call_id': 'delegate', 'tool_name': 'delegate'}, 10)
    append(path, 'delegate:agent_spawned', {'tool_call_id': 'delegate', 'sub_session_id': 'child'}, 11)
    append(event_path(session, 'child'), 'tool:post', {'session_id': 'child', 'tool_call_id': 'child-tool', 'result': 'done'}, 12)
    transcript = [{'role': 'user', 'content': 'First'}, {'role': 'user', 'content': 'Recovered observation'},
        {'role': 'assistant', 'content': [{'type': 'tool_use', 'id': 'delegate', 'name': 'delegate', 'input': {}}]}]
    (path.parent.parent / 'transcript.jsonl').write_text(''.join(json.dumps(row) + '\n' for row in transcript))
    original = copy.deepcopy(session['execution']['retiredUsageNodes'])
    tree = EventLogView(None).read(session)
    assert {row['turnId'] for row in tree['nodes']} == ({'first'} if worker_root == 'app' else {'native-turn:later'})
    assert tree['retiredUsageNodes'] == original


def test_child_call_exact_turn_survives_later_worker_turn(source):
    session, path = source
    session['execution'] = {'nodes': [], 'turns': [{'id': 'old'}, {'id': 'new', 'anchorMessageId': 'user'}],
        'retiredUsageNodes': [{'id': 'worker:child', 'kind': 'worker', 'sessionId': 'child',
            'rootSessionId': 'app', 'turnId': 'new', 'parentId': 'tool:native:delegate'}]}
    append(path, 'tool:pre', {'tool_call_id': 'delegate', 'tool_name': 'delegate'}, 10)
    append(path, 'delegate:agent_spawned', {'tool_call_id': 'delegate', 'sub_session_id': 'child'}, 11)
    for turn in ('old', 'new'):
        call = {'id': turn + '-call', 'kind': 'llm', 'sessionId': 'child', 'rootSessionId': 'app',
            'turnId': turn, 'producerId': 'host', 'revision': 2, 'phase': 'completed',
            'startedAt': 12, 'endedAt': 13, 'model': 'fixture', 'usage': {'totalTokens': 2, 'costUsd': .1}}
        session['execution']['retiredUsageNodes'].append(call)
        append(event_path(session, 'child'), 'execution:node', {**call, 'session_id': 'child'}, 13)
    tree = EventLogView(None).read(session)
    assert {row['id']: row['turnId'] for row in tree['nodes'] if row['kind'] == 'llm'} == {'old-call': 'old', 'new-call': 'new'}
    assert {row['id']: row['aggregateUsage']['calls'] for row in tree['turns']} == {'old': 1, 'new': 1}


@pytest.mark.parametrize('provenance', [{'purpose':'session-naming'}, {'origin_module':'hooks-session-naming'}])
def test_native_naming_retains_background_identity_after_reload(source, provenance):
    session, path = source
    from amplifier_web.browser_detail import work_segments
    # Same provider/model, overlapping calls, no request IDs. Provenance is
    # enough to keep auxiliary and foreground durations/results separate.
    append(path, 'llm:request', {'provider':'fixture','model':'offline'}, 10)
    append(path, 'llm:request', {'provider':'fixture','model':'offline', **provenance}, 11)
    append(path, 'llm:response', {'provider':'fixture','model':'offline','usage':{'input_tokens':3,'output_tokens':2}, **provenance}, 12)
    append(path, 'llm:response', {'provider':'fixture','model':'offline','usage':{'input_tokens':30,'output_tokens':20}}, 13)
    before = path.read_bytes()
    session['execution'] = EventLogView(None).read(session)
    rows = session['execution']['nodes']
    naming = next(row for row in rows if row.get('label') == 'Session naming')
    assert naming['lifecycle'] == 'background'
    assert naming['startedAt'] == 11 and naming['endedAt'] == 12
    assert session['execution']['aggregateUsage']['totalTokens'] == 55
    _, segments = work_segments(session)
    assert sum(row['aggregateUsage']['totalTokens'] for row in segments) == 50
    assert path.read_bytes() == before


def test_event_association_index_does_not_keep_large_prompt_payloads(tmp_path):
    from amplifier_web.event_log_view import EventIndex, retained_index_size
    path = tmp_path / 'events.jsonl'
    prompt = 'synthetic ' + 'x' * 1_000_000
    with path.open('w') as stream:
        for _ in range(8):
            stream.write(json.dumps({'event': 'prompt:submit',
                                    'data': {'session_id': 's', 'prompt': prompt}}) + '\n')
    index = EventIndex(path, 's')
    assert index.refresh()
    assert len(index.association_events) == 8
    assert retained_index_size(index) < 100_000
    assert all('prompt' not in event['data'] for event in index.association_events)


@pytest.mark.parametrize('raw_key', ['raw', 'raw_response'])
@pytest.mark.parametrize('large', [False, True])
def test_recorded_response_is_lazy_and_survives_host_call_merge(source, tmp_path, raw_key, large):
    session, path = source
    raw = {'output': [{'content': 'PRIVATE RESPONSE CONTENT ' * (4000 if large else 1)}],
           'usage': {'input_tokens': 5, 'output_tokens': 1}}
    append(path, 'provider:request', {'kind': 'llm', 'id': 'stable-response', 'sessionId': 'native',
           'provider': 'test', 'model': 'fixture', 'startedAt': 9, 'phase': 'running'}, 9)
    append(path, 'llm:request', {'request_id': 'pair', 'provider': 'test', 'model': 'fixture',
           'raw': {'input': 'PRIVATE REQUEST CONTENT'}}, 10)
    append(path, 'llm:response', {'request_id': 'pair', 'provider': 'test', 'model': 'fixture',
           raw_key: raw, 'request_capture': {'redacted': True, 'truncated': large},
           'usage': {'input_tokens': 5, 'output_tokens': 1}}, 12)
    append(path, 'llm:response', {'kind': 'llm', 'id': 'stable-response', 'sessionId': 'native',
           'provider': 'test', 'model': 'fixture', 'startedAt': 9, 'endedAt': 12.1,
           'phase': 'completed', 'usage': {'inputTokens': 5, 'outputTokens': 1}}, 12.1)
    before = path.read_bytes()
    session['execution'] = EventLogView(None).read(session)
    node, = page(session, 'nodes')['items']
    assert node['id'] == node['responseDetail']['id'] == 'stable-response'
    assert node['responseCapture'] == {'redacted': True, 'truncated': large}
    assert len(json.dumps(node)) < 3000
    assert all(key not in node for key in ('request', 'response', '_eventFields'))
    assert 'PRIVATE' not in json.dumps(node)
    assert json.loads(read_text(session, {**node['responseDetail'], 'complete': 'true'})['value']) == raw
    assert json.loads(read_text(session, {**node['requestDetail'], 'complete': 'true'})['value']) == {'input': 'PRIVATE REQUEST CONTENT'}
    persist(tmp_path/'app', {'sessions': [session]}, {})
    saved = (path.parent.parent/'unified/view.json').read_text()
    assert 'responseDetail' not in saved and 'PRIVATE RESPONSE CONTENT' not in saved
    assert path.read_bytes() == before
    path.write_text(path.read_text().replace('PRIVATE RESPONSE CONTENT', 'CHANGED RESPONSE CONTENT'))
    with pytest.raises(ValueError, match='changed'):
        read_text(session, {**node['responseDetail'], 'complete': 'true'})


def test_response_without_request_and_no_fabricated_response(source):
    session, path = source
    append(path, 'llm:response', {'request_id': 'only-response', 'model': 'fixture',
           'raw_response': 'Provider text... [truncated]'}, 10)
    append(path, 'llm:response', {'request_id': 'no-recording', 'model': 'fixture',
           'usage': {'output_tokens': 20}}, 11)
    session['execution'] = EventLogView(None).read(session)
    rows = page(session, 'nodes')['items']
    recorded = next(row for row in rows if row.get('responseDetail'))
    assert 'requestDetail' not in recorded
    assert read_text(session, {**recorded['responseDetail'], 'complete': 'true'})['value'] == 'Provider text... [truncated]'
    missing = next(row for row in rows if row != recorded)
    assert 'responseDetail' not in missing


@pytest.mark.parametrize('field', ['request', 'response'])
def test_model_recording_is_not_formatted_until_explicit_read(source, monkeypatch, field):
    from amplifier_web import event_log_view as events
    session, path = source
    raw = {'large_recording': ['retained exact payload'] * 20000}
    append(path, 'llm:request', {'request_id': 'one', **({'raw': raw} if field == 'request' else {})})
    if field == 'response':
        append(path, 'llm:response', {'request_id': 'one', 'raw': raw}, 11)
    real, formatted = events.text, []
    def text(value):
        if isinstance(value, dict) and 'large_recording' in value:
            formatted.append(True)
        return real(value)
    monkeypatch.setattr(events, 'text', text)
    session['execution'] = EventLogView(None).read(session)
    assert not formatted
    reference = session['execution']['nodes'][0][field + 'Detail']
    assert reference['digestKind'] == 'event-field-v1' and 'length' not in reference
    assert json.loads(read_text(session, {**reference, 'complete': 'true'})['value']) == raw
    assert formatted == [True]
    with pytest.raises(ValueError, match='changed'):
        read_text(session, {**reference, 'digest': '0' * 64})


def test_completed_call_index_preserves_exact_matching_and_bounds_candidates():
    from amplifier_web.event_log_view import CompletedModelCalls, same_model_call
    rows = [{'id': str(i), 'kind': 'llm', 'model': 'test', 'provider': 'test',
             'startedAt': i * 5, 'endedAt': i * 5 + 2, 'usage': {'inputTokens': i}}
            for i in range(10000)]
    index = CompletedModelCalls(rows)
    for ended in (0, 1.01, 2, 2.99, 3, 20002, 49997, float('nan'), float('inf'), None):
        observed = dict(rows[4000], endedAt=ended)
        candidates = list(index.candidates(observed))
        assert len(candidates) <= 1
        assert [row['id'] for row in candidates if same_model_call(observed, row)] == [
            row['id'] for row in rows if same_model_call(observed, row)]
    # Appended host-only observations participate in later duplicate matching.
    appended = dict(rows[0], id='later', endedAt=100000)
    index.add(appended)
    assert list(index.candidates(appended)) == [appended]


def test_projection_diagnostics_count_requested_descendants_without_contents(source):
    from amplifier_web.performance_diagnostics import PerformanceDiagnostics
    session, path = source
    append(path, 'tool:pre', {'tool_call_id': 'delegate-a', 'tool_name': 'delegate'})
    append(path, 'delegate:agent_spawned', {'tool_call_id': 'delegate-a', 'sub_session_id': 'child-a'})
    child_path = event_path(session, 'child-a')
    append(child_path, 'tool:pre', {'session_id': 'child-a', 'tool_call_id': 'delegate-b', 'tool_name': 'delegate'})
    append(child_path, 'delegate:agent_spawned', {'session_id': 'child-a', 'tool_call_id': 'delegate-b', 'sub_session_id': 'child-b'})
    append(event_path(session, 'child-b'), 'tool:post',
           {'session_id': 'child-b', 'tool_call_id': 'leaf', 'result': 'private diagnostic sentinel'})
    session['workers'] = [{'id': 'child-a', 'sessionId': 'child-a'}]
    expected = EventLogView(None).read(copy.deepcopy(session))
    diagnostics = PerformanceDiagnostics()
    view = EventLogView(SimpleNamespace(performance_diagnostics=diagnostics))
    assert view.read(session) == expected
    snapshot = diagnostics.snapshot()
    assert {key: snapshot['counters']['events.project.' + key] for key in ('indexes', 'paths', 'workers', 'nodes')} == {
        'indexes': 3, 'paths': 4, 'workers': 2, 'nodes': 3}
    for stage in ('scan', 'bindings', 'rows', 'associate', 'join', 'usage', 'retain'):
        assert snapshot['operations']['events.' + stage]['count'] == 1
    encoded = json.dumps(snapshot)
    assert str(path) not in encoded and 'private diagnostic sentinel' not in encoded


async def test_projection_rebuild_diagnostics_distinguish_input_source_and_root(source):
    import asyncio
    from amplifier_web.performance_diagnostics import PerformanceDiagnostics
    session, path = source
    append(path, 'tool:pre', {'tool_call_id': 'one', 'tool_name': 'bash'})
    diagnostics = PerformanceDiagnostics()
    service = SimpleNamespace(_session=lambda _: session, lock=asyncio.Lock(), closed=False,
                              _publish=lambda **kwargs: None, performance_diagnostics=diagnostics)
    view = EventLogView(service)
    await view.refresh(session['id'])
    await view.refresh(session['id'])
    append(path, 'tool:post', {'tool_call_id': 'one', 'result': 'complete'})
    await view.refresh(session['id'])
    session['messages'].append({'id': 'next', 'role': 'user', 'createdAt': 11})
    await view.refresh(session['id'])
    session['runtimeSessionId'] = 'changed-root'
    await view.refresh(session['id'])
    counters = diagnostics.snapshot()['counters']
    assert {key: counters['events.rebuild.' + key] for key in ('cold', 'input', 'source', 'root')} == {
        'cold': 1, 'input': 1, 'source': 1, 'root': 1}
    assert counters['events.projection.reused'] == 1
    assert counters['events.source.events.resized'] == 1
    assert str(path) not in json.dumps(diagnostics.snapshot())


@pytest.mark.parametrize('name,kind', [
    ('events.jsonl', 'events'), ('transcript.jsonl', 'transcript'),
    ('transcript.jsonl.backup', 'transcript'), ('transcript.jsonl.append-pending', 'transcript')])
def test_source_rebuild_reasons_distinguish_tracking_from_canonical_changes(name, kind):
    from amplifier_web.event_log_view import source_change_reasons
    path = '/private/workspace/session-sentinel/' + name
    stamp = ((1, 2), 100, 30, 40)
    present, missing = [(path, stamp)], [(path, None)]
    assert list(source_change_reasons(present, present)) == []
    assert list(source_change_reasons(missing, missing)) == []
    for before, after, reason in (
            ([], missing, 'tracked'), (missing, [], 'tracked'),
            ([], present, 'tracked'), (present, [], 'tracked'),
            (missing, present, 'appeared'), (present, missing, 'disappeared'),
            (present, [(path, ((1, 3), 101, 31, 41))], 'replaced'),
            (present, [(path, ((1, 2), 101, 31, 41))], 'resized'),
            (present, [(path, ((1, 2), 100, 31, 40))], 'metadata'),
            (present, [(path, ((1, 2), 100, 30, 41))], 'metadata')):
        reasons = list(source_change_reasons(before, after))
        assert reasons == [(kind, reason)]  # One strongest reason per source.
        assert 'sentinel' not in json.dumps(reasons)


def test_projection_stage_failure_closes_measurement_and_preserves_retry(source, monkeypatch):
    from amplifier_web.performance_diagnostics import PerformanceDiagnostics
    session, path = source
    append(path, 'tool:post', {'tool_call_id': 'one', 'result': 'saved'})
    diagnostics = PerformanceDiagnostics()
    view = EventLogView(SimpleNamespace(performance_diagnostics=diagnostics))
    def failed_rows(*args, **kwargs):
        raise ValueError('private diagnostic sentinel')
    with monkeypatch.context() as patch:
        patch.setattr(EventIndex, 'rows', failed_rows)
        with pytest.raises(ValueError, match='sentinel'):
            view.read(session)
    assert not view.indexes
    assert diagnostics.snapshot()['operations']['events.rows']['count'] == 1
    assert view.read(session)['nodes'][0]['output'] == 'saved'
    assert diagnostics.snapshot()['operations']['events.rows']['count'] == 2
    assert 'private diagnostic sentinel' not in json.dumps(diagnostics.snapshot())


@pytest.mark.parametrize('observed', [False, True])
def test_current_worker_observation_survives_canonical_refresh_without_reviving_other_runs(source, observed):
    from amplifier_web.work_windows import WorkWindows
    session, path = source
    for call, at in [('earlier', 10), ('current', 20)]:
        append(path, 'tool:pre', {'tool_call_id': call, 'tool_name': 'delegate'}, at)
        append(path, 'delegate:agent_spawned',
               {'tool_call_id': call, 'sub_session_id': 'child', 'agent': 'reviewer'}, at + 1)
        append(path, 'tool:post', {'tool_call_id': call, 'tool_name': 'delegate', 'result': 'done'}, at + 2)
    original = path.read_bytes()
    session['execution'] = EventLogView(None).read(session)
    workers = [row for row in session['execution']['nodes'] if row['kind'] == 'worker']
    assert len(workers) == 2
    current = next(row for row in workers if row['parentId'].endswith(':current'))
    current.update(liveObservation=observed, rootSessionId='app', phase='completed', endedAt=24,
                   runId='current-run', summary='The current review is complete.')
    current_id = current['id']
    # Rebuilding the canonical display must retain the observed worker's place
    # in the bounded live tree. A separate run in the same child stays historic.
    for _ in range(2):
        session['execution'] = EventLogView(None).read(EventLogView.projection_input(session))
        view = WorkWindows(None).live_view(session)
        visible = [row for row in view['execution']['nodes'] if row['kind'] == 'worker']
        assert [row['id'] for row in visible] == ([current_id] if observed else [])
        if observed:
            assert visible[0]['runId'] == 'current-run'
            assert visible[0]['phase'] == 'completed'
            assert visible[0]['parentId'].endswith(':current')
    assert path.read_bytes() == original


def test_event_log_view_extracts_thinking_display_from_top_level_and_raw_thinking(source):
    _, path = source
    append(path, 'llm:request', {
        'request_id': 'top', 'model': 'claude-opus-5-6', 'provider': 'anthropic',
        'thinking_enabled': True, 'thinking_display': 'titles',
    }, 10)
    append(path, 'llm:request', {
        'request_id': 'wire', 'model': 'claude-sonnet-5-6', 'provider': 'anthropic',
        'thinking_enabled': True, 'raw': {'thinking': {'type': 'adaptive', 'display': 'summarized'}},
    }, 11)
    index = EventIndex(path, 'native')
    index.refresh()
    by_model = {row['model']: row['requestInfo'] for row in index.rows()}
    assert by_model['claude-opus-5-6']['thinking_display'] == 'titles'
    assert by_model['claude-sonnet-5-6']['thinking_display'] == 'summarized'
